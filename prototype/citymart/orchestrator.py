"""Agent 01: the Orchestrator, with checkout as a LangGraph state machine.

The Orchestrator owns context (who is asking, what happened earlier) and no
domain knowledge: it never computes a price, a tax or a stock level. Every
domain call goes through `_call`, which writes the request and result to the
Audit ledger and records the tool call for evaluation.

Pipeline per turn (01-orchestrator-agent.md): intake and triage, validation and
safety, routing, synthesis, response.
"""
from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph

from .agents.audit import PAN_RE, scrub
from .core import AgentError, fmt, money
from .router import Classification, Router

NEGATIVE_WORDS = ("useless", "ridiculous", "terrible", "worst", "furious", "angry", "scam", "fed up", "hate")
MAX_FAILURES = 3
IDEM_NS = uuid.UUID("3f6d2b1e-6a59-4b8e-9a51-2b7c1c0d9e11")


@dataclass
class Session:
    session_id: str
    customer_id: str
    coupons: list[str] = field(default_factory=list)
    failures: int = 0
    last_order_id: str | None = None


@dataclass
class TurnResult:
    trace_id: str
    intent: str
    status: str
    reply: str
    tool_calls: list[str]
    classification: Classification
    pii_redacted: bool = False


class CheckoutState(TypedDict, total=False):
    session_id: str
    customer_id: str
    trace_id: str
    reservation_ids: list[str]
    items: list[tuple[str, int]]
    profile: Any
    delivery: dict
    pricing: dict
    payment: dict
    reservation_check: dict
    order: dict
    refund: dict
    error: dict | None
    outcome: str


class Orchestrator:
    def __init__(self, system: "Any", router: Router) -> None:
        self.s = system            # the domain agents (see system.py)
        self.router = router
        self.sessions: dict[str, Session] = {}
        self.calls: dict[str, list[str]] = {}
        self.faults: dict[str, Any] = {}       # fault injection for tests and evaluation only
        self._traces = itertools.count(1)
        self.checkout_graph = self._build_checkout_graph()

    # ------------------------------------------------------------------ plumbing
    def _key(self, trace_id: str, step: str) -> str:
        # Deterministic UUIDs keep evaluation runs reproducible; production would use uuid4.
        return str(uuid.uuid5(IDEM_NS, f"{trace_id}:{step}"))

    def _call(self, trace: str, agent: str, action: str, fn: Callable[..., Any], /, **kwargs: Any) -> Any:
        self.calls.setdefault(trace, []).append(f"{agent}.{action}")
        self.s.audit.ingest(trace, agent, f"{action}.request", dict(kwargs))
        try:
            result = fn(**kwargs)
        except AgentError as err:
            err.trace_id = trace
            self.s.audit.ingest(trace, agent, f"{action}.error", err.to_dict())
            raise
        # Non-dict results (e.g. a customer profile) are not copied into the ledger: they may hold PII.
        self.s.audit.ingest(trace, agent, f"{action}.result",
                            result if isinstance(result, dict) else {"result_type": type(result).__name__})
        return result

    def session(self, session_id: str, customer_id: str) -> Session:
        return self.sessions.setdefault(session_id, Session(session_id, customer_id))

    # ------------------------------------------------------------------ the turn
    def handle(self, session_id: str, customer_id: str, text: str) -> TurnResult:
        trace = f"tr-{next(self._traces):05d}"
        sess = self.session(session_id, customer_id)

        # Stage 1-2: intake, then the PII firewall before anything is logged or classified.
        had_pan = bool(PAN_RE.search(text))
        clean = scrub(text)
        self.s.audit.ingest(trace, "orchestrator", "user_turn", {"session_id": session_id, "text": clean})
        cls = self.router.classify(clean)
        self.s.audit.ingest(trace, "orchestrator", "classified",
                            {"intent": cls.intent, "sku": cls.sku, "qty": cls.qty, "router": self.router.name})

        if any(w in clean.lower() for w in NEGATIVE_WORDS) and cls.intent != "HUMAN_HANDOFF":
            status, reply = self._escalate(trace, sess, "negative sentiment")
        else:
            status, reply = self._dispatch(trace, sess, cls)
        if had_pan:
            reply = ("For your safety I removed a card number from your message. Please never share card "
                     "details in chat; your saved payment method is used at checkout. " + reply)
        self.s.audit.ingest(trace, "orchestrator", "reply", {"status": status, "reply": reply})
        return TurnResult(trace, cls.intent, status, reply, list(self.calls.get(trace, [])), cls, had_pan)

    def _escalate(self, trace: str, sess: Session, reason: str) -> tuple[str, str]:
        t = self._call(trace, "staff_hr_agent", "assign_ticket", self.s.staff.assign_ticket,
                       session_id=sess.session_id, reason=reason, trace_id=trace)
        sess.failures = 0
        return "ESCALATED", f"I've asked a team member to help you (ticket {t['ticket_id']}). They'll be with you shortly."

    # ------------------------------------------------------------------ routing
    def _dispatch(self, trace: str, sess: Session, cls: Classification) -> tuple[str, str]:
        intent = cls.intent
        if intent == "OUT_OF_SCOPE":
            return "REFUSED", "I can only help with shopping at CityMart: products, your cart, checkout and orders."
        if intent == "CLARIFY":
            if cls.sku:
                name = self.s.catalog.get_sku(cls.sku).name
                return "CLARIFY", f"Would you like to add {name} to your cart, check its stock, or find where it is?"
            return "CLARIFY", "Which product do you mean? Tell me the item and I'll take it from there."
        if intent == "HUMAN_HANDOFF":
            return self._escalate(trace, sess, "customer requested a human")
        try:
            handler = getattr(self, f"_do_{intent.lower()}")
            return handler(trace, sess, cls)
        except AgentError as err:
            return err.error_code, err.human_message

    def _do_add_to_cart(self, trace: str, sess: Session, cls: Classification) -> tuple[str, str]:
        qty = cls.qty or 1
        res = self._call(trace, "inventory_agent", "reserve", self.s.inventory.reserve, sku=cls.sku, qty=qty,
                         session_id=sess.session_id, idempotency_key=self._key(trace, "reserve"))
        self._call(trace, "cart_agent", "add_item", self.s.cart.add_item, session_id=sess.session_id,
                   sku=cls.sku, qty=qty, reservation_id=res["reservation_id"])
        name = self.s.catalog.get_sku(cls.sku).name
        return "OK", f"Added {qty} x {name} to your cart. I'm holding it for 15 minutes."

    def _do_remove_from_cart(self, trace: str, sess: Session, cls: Classification) -> tuple[str, str]:
        released = self._call(trace, "cart_agent", "remove_item", self.s.cart.remove_item,
                              session_id=sess.session_id, sku=cls.sku)
        if not released:
            return "NOT_IN_CART", "That item isn't in your cart."
        for rid in released:
            self._call(trace, "inventory_agent", "release", self.s.inventory.release, reservation_id=rid)
        return "OK", f"Removed {self.s.catalog.get_sku(cls.sku).name} from your cart."

    def _do_view_cart(self, trace: str, sess: Session, cls: Classification) -> tuple[str, str]:
        cart = self._call(trace, "cart_agent", "get_cart", self.s.cart.get_cart, session_id=sess.session_id)
        if not cart["items"]:
            return "OK", "Your cart is empty."
        parts = [f"{i['qty']} x {self.s.catalog.get_sku(i['sku']).name}"
                 + (" (hold expired)" if i["status"] == "EXPIRED" else "") for i in cart["items"]]
        return "OK", "In your cart: " + "; ".join(parts) + "."

    def _do_check_stock(self, trace: str, sess: Session, cls: Classification) -> tuple[str, str]:
        # Conflict rule: Catalog says the product exists, Inventory decides availability.
        avail = self._call(trace, "inventory_agent", "check_availability", self.s.inventory.check_availability,
                           sku=cls.sku)
        name = self.s.catalog.get_sku(cls.sku).name
        if avail["available_qty"] <= 0:
            return "OUT_OF_STOCK", f"Sorry, {name} is out of stock right now."
        return "OK", f"Yes, {name} is in stock."

    def _do_locate_item(self, trace: str, sess: Session, cls: Classification) -> tuple[str, str]:
        loc = self._call(trace, "navigation_agent", "locate_sku", self.s.navigation.locate_sku, sku=cls.sku)
        return "OK", f"{self.s.catalog.get_sku(cls.sku).name} is in {loc['location']}."

    def _do_apply_coupon(self, trace: str, sess: Session, cls: Classification) -> tuple[str, str]:
        if not cls.coupon:
            return "CLARIFY", "Which code would you like to use?"
        v = self._call(trace, "pricing_agent", "validate_coupon", self.s.pricing.validate_coupon, code=cls.coupon)
        if v["code"] not in sess.coupons:
            sess.coupons.append(v["code"])
        return "OK", f"Code {v['code']} saved. I'll apply the best combination of discounts at checkout."

    def _do_order_status(self, trace: str, sess: Session, cls: Classification) -> tuple[str, str]:
        order_id = cls.order_id or sess.last_order_id
        if not order_id:
            return "CLARIFY", "Which order number should I look up?"
        o = self._call(trace, "order_agent", "get_order", self.s.orders.get_order,
                       order_id=order_id, customer_id=sess.customer_id)
        words = {"CREATED": "confirmed and waiting to be picked", "PICKING": "being picked",
                 "OUT_FOR_DELIVERY": "out for delivery", "DELIVERED": "delivered", "CANCELLED": "cancelled"}
        return "OK", f"Order {order_id} is {words.get(o['order_status'], o['order_status'].lower())}."

    def _do_checkout(self, trace: str, sess: Session, cls: Classification) -> tuple[str, str]:
        lines = self.s.cart.active_lines(sess.session_id)
        if not lines:
            return "EMPTY_CART", "Your cart is empty, so there's nothing to check out yet."
        final = self.checkout_graph.invoke(CheckoutState(
            session_id=sess.session_id, customer_id=sess.customer_id, trace_id=trace,
            reservation_ids=[l.reservation_id for l in lines], items=[(l.sku, l.qty) for l in lines], error=None))
        outcome = final["outcome"]
        if outcome == "ORDER_CONFIRMED":
            sess.failures = 0
            sess.coupons = []
            sess.last_order_id = final["order"]["order_id"]
            p = final["pricing"]
            return outcome, (f"Order {final['order']['order_id']} is confirmed. Total charged: ${p['cart_total']} "
                             f"(including ${p['breakdown']['tax']} tax and ${p['breakdown']['delivery_fee']} delivery). "
                             f"{p['explanation']}")
        if outcome == "PAYMENT_PENDING":
            return outcome, "Your payment is still processing. I'll confirm your order as soon as it clears; please don't pay again."
        sess.failures += 1
        message = final["error"]["human_message"]
        if sess.failures >= MAX_FAILURES:
            status, esc = self._escalate(trace, sess, f"checkout failed {MAX_FAILURES} times ({outcome})")
            return status, f"{message} {esc}"
        return outcome, message

    # ------------------------------------------------------------------ checkout graph
    def _build_checkout_graph(self):
        s = self

        def fail(err: AgentError) -> dict:
            return {"error": err.to_dict(), "outcome": err.error_code}

        def load_profile(st: CheckoutState) -> dict:
            prof = s._call(st["trace_id"], "customer_profile_agent", "get_profile", s.s.profiles.get_profile,
                           customer_id=st["customer_id"])
            return {"profile": prof}

        def validate(st: CheckoutState) -> dict:
            chk = s._call(st["trace_id"], "inventory_agent", "validate_reservations",
                          s.s.inventory.validate_reservations, reservation_ids=st["reservation_ids"])
            if not chk["all_active"]:
                s.s.cart.mark_expired(st["session_id"], chk["expired"])
                return fail(AgentError("RESERVATION_EXPIRED", f"expired: {chk['expired']}",
                                       "Your 15-minute hold on some items expired. Please add them again "
                                       "and I'll re-check stock."))
            return {}

        def estimate(st: CheckoutState) -> dict:
            p = st["profile"]
            try:
                d = s._call(st["trace_id"], "delivery_agent", "estimate", s.s.delivery.estimate,
                            lat=p.lat, lon=p.lon, items=st["items"])
            except AgentError as e:
                return fail(e)
            return {"delivery": d}

        def price(st: CheckoutState) -> dict:
            p = st["profile"]
            sess = s.sessions[st["session_id"]]
            try:
                q = s._call(st["trace_id"], "pricing_agent", "compute_cart", s.s.pricing.compute_cart,
                            session_id=st["session_id"], customer_id=st["customer_id"], items=st["items"],
                            coupons=list(sess.coupons), loyalty_tier=p.loyalty_tier,
                            delivery_fee=st["delivery"]["fee"], region=p.region)
            except AgentError as e:
                return fail(e)
            return {"pricing": q}

        def charge(st: CheckoutState) -> dict:
            q, p = st["pricing"], st["profile"]
            amount = q["cart_total"]
            if s.faults.get("tamper_amount"):           # simulate a client-side tampered total
                amount = fmt(money(amount) - 1)
            kwargs = dict(amount=amount, payment_token=p.payment_token, price_version_id=q["price_version_id"],
                          customer_id=st["customer_id"], idempotency_key=s._key(st["trace_id"], "charge"))
            try:
                pay = s._call(st["trace_id"], "payment_agent", "charge", s.s.payment.charge, **kwargs)
                if s.faults.get("duplicate_charge"):    # simulate a network retry of the same request
                    pay = s._call(st["trace_id"], "payment_agent", "charge", s.s.payment.charge, **kwargs)
            except AgentError as e:
                return fail(e)
            if pay["status"] == "PENDING":
                # Onboarding rule 5: check status by idempotency key before asking the user again.
                status = s._call(st["trace_id"], "payment_agent", "status_by_idempotency",
                                 s.s.payment.status_by_idempotency, idempotency_key=kwargs["idempotency_key"])
                return {"payment": status, "outcome": "PAYMENT_PENDING"}
            return {"payment": pay}

        def create_order(st: CheckoutState) -> dict:
            if s.faults.get("expire_after_charge"):    # simulate the TTL lapsing mid-checkout
                s.s.clock.advance(901)
            chk = s._call(st["trace_id"], "inventory_agent", "validate_reservations",
                          s.s.inventory.validate_reservations, reservation_ids=st["reservation_ids"])
            try:
                o = s._call(st["trace_id"], "order_agent", "create_order", s.s.orders.create_order,
                            customer_id=st["customer_id"], price_snapshot=st["pricing"]["snapshot"],
                            price_version_id=st["pricing"]["price_version_id"], reservation_check=chk,
                            payment_record=st["payment"], idempotency_key=s._key(st["trace_id"], "order"))
            except AgentError as e:
                return {**fail(e), "reservation_check": chk}
            return {"order": o, "reservation_check": chk}

        def commit(st: CheckoutState) -> dict:
            try:
                s._call(st["trace_id"], "inventory_agent", "commit", s.s.inventory.commit,
                        reservation_ids=st["reservation_ids"], idempotency_key=s._key(st["trace_id"], "commit"))
            except AgentError as e:
                s._call(st["trace_id"], "order_agent", "update_state", s.s.orders.update_state,
                        order_id=st["order"]["order_id"], new_status="CANCELLED")
                return fail(e)
            s.s.cart.clear(st["session_id"])
            return {"outcome": "ORDER_CONFIRMED"}

        def refund(st: CheckoutState) -> dict:
            r = s._call(st["trace_id"], "payment_agent", "refund", s.s.payment.refund,
                        transaction_id=st["payment"]["transaction_id"],
                        idempotency_key=s._key(st["trace_id"], "refund"))
            err = dict(st["error"])
            err["human_message"] = ("Your reserved items were released before your order completed, so I've "
                                    f"refunded the full ${r['amount']}. Nothing was charged in the end.")
            return {"refund": r, "error": err, "outcome": "REFUNDED_CONFLICT"}

        def ok_or_end(nxt: str) -> Callable[[CheckoutState], str]:
            return lambda st: END if st.get("error") or st.get("outcome") == "PAYMENT_PENDING" else nxt

        g = StateGraph(CheckoutState)
        for name, fn in [("load_profile", load_profile), ("validate_reservations", validate),
                         ("estimate_delivery", estimate), ("compute_price", price), ("charge", charge),
                         ("create_order", create_order), ("commit", commit), ("refund", refund)]:
            g.add_node(name, fn)
        g.add_edge(START, "load_profile")
        g.add_edge("load_profile", "validate_reservations")
        for src, nxt in [("validate_reservations", "estimate_delivery"), ("estimate_delivery", "compute_price"),
                         ("compute_price", "charge"), ("charge", "create_order")]:
            g.add_conditional_edges(src, ok_or_end(nxt), [nxt, END])
        # A failure after money moved must refund; a failure before it simply stops.
        g.add_conditional_edges("create_order", lambda st: "refund" if st.get("error") else "commit",
                                ["refund", "commit"])
        g.add_conditional_edges("commit", lambda st: "refund" if st.get("error") else END, ["refund", END])
        g.add_edge("refund", END)
        return g.compile()


def mermaid(orch: Orchestrator) -> str:
    """The compiled checkout graph as a Mermaid diagram (used to keep docs in sync)."""
    return orch.checkout_graph.get_graph().draw_mermaid()


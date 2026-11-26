"""Agents 10, 06, 08, 09 and 12: Delivery, Pricing, Payment, Order and Staff & HR.

Delivery is the sole authority on the delivery fee and the service radius.
Pricing runs the price waterfall and returns a signed, expiring snapshot.
Payment charges only an amount that matches a valid Pricing snapshot, and is
idempotent. Order writes an immutable record with a forward-only lifecycle.
Staff & HR opens escalation tickets for humans.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import itertools
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from ..core import AgentError, Clock, IdempotencyStore, fmt, iso, money
from .catalog import CatalogAgent

# --------------------------------------------------------------------------- Delivery


@dataclass(frozen=True)
class DeliveryConfig:
    store_lat: float = 40.7128
    store_lon: float = -74.0060
    max_radius_km: float = 15.0
    base_fee: Decimal = Decimal("2.99")
    per_km: Decimal = Decimal("0.25")
    per_kg: Decimal = Decimal("0.10")
    free_delivery_over: Decimal = Decimal("100.00")   # decision D2


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


class DeliveryAgent:
    """Reads list prices and weights from Catalog (read-only) to apply the free-delivery rule."""

    def __init__(self, catalog: CatalogAgent, config: DeliveryConfig | None = None) -> None:
        self.catalog = catalog
        self.cfg = config or DeliveryConfig()

    def estimate(self, lat: float, lon: float, items: list[tuple[str, int]]) -> dict:
        km = haversine_km(self.cfg.store_lat, self.cfg.store_lon, lat, lon)
        if km > self.cfg.max_radius_km:
            raise AgentError("UNSERVICEABLE", f"distance {km:.1f} km exceeds {self.cfg.max_radius_km} km",
                             f"Sorry, we only deliver within {self.cfg.max_radius_km:g} km of the store.")
        products = [(self.catalog.get_sku(sku), qty) for sku, qty in items]
        cart_value = sum((p.list_price * qty for p, qty in products), Decimal("0"))
        weight = sum((p.weight_kg * qty for p, qty in products), Decimal("0"))
        if cart_value > self.cfg.free_delivery_over:
            fee = money("0")
        else:
            fee = money(self.cfg.base_fee + self.cfg.per_km * Decimal(str(round(km, 2))) + self.cfg.per_kg * weight)
        return {"status": "OK", "serviceable": True, "distance_km": round(km, 2),
                "fee": fmt(fee), "eta_minutes": int(20 + 2 * km)}


# --------------------------------------------------------------------------- Pricing


@dataclass(frozen=True)
class Promotion:
    code: str
    kind: str                 # PERCENT | FIXED | FREE_SHIPPING
    value: Decimal = Decimal("0")
    stackable: bool = False
    min_subtotal: Decimal = Decimal("0")


DEFAULT_PROMOTIONS = {
    p.code: p for p in [
        Promotion("SUMMER20", "PERCENT", Decimal("20"), stackable=False),
        Promotion("WELCOME10", "PERCENT", Decimal("10"), stackable=False),
        Promotion("SAVE5", "FIXED", Decimal("5.00"), stackable=True, min_subtotal=Decimal("25.00")),
        Promotion("FREESHIP", "FREE_SHIPPING", stackable=True),
    ]
}
LOYALTY_PERCENT = {"GOLD": Decimal("5"), "SILVER": Decimal("3"), "BRONZE": Decimal("0")}
TAX_RATES = {"NY": Decimal("0.08875"), "DEFAULT": Decimal("0.08")}
SNAPSHOT_TTL_SECONDS = 900


class PricingAgent:
    def __init__(self, clock: Clock, catalog: CatalogAgent, secret: bytes,
                 promotions: dict[str, Promotion] | None = None) -> None:
        self.clock = clock
        self.catalog = catalog
        self._secret = secret
        self.promotions = promotions if promotions is not None else dict(DEFAULT_PROMOTIONS)
        self._nonce = itertools.count(1)

    def validate_coupon(self, code: str) -> dict:
        promo = self.promotions.get(code.upper())
        if promo is None:
            raise AgentError("INVALID_COUPON", f"unknown coupon {code}", f"Sorry, {code} isn't a valid code.")
        return {"status": "OK", "code": promo.code, "stackable": promo.stackable, "kind": promo.kind}

    def compute_cart(self, session_id: str, customer_id: str, items: list[tuple[str, int]],
                     coupons: list[str], loyalty_tier: str, delivery_fee: str, region: str) -> dict:
        """The 5-stage price waterfall (06-pricing-agent.md). Deterministic for the same inputs."""
        if not items:
            raise AgentError("EMPTY_CART", "no items to price", "Your cart is empty.")
        # 1. List prices.
        lines, subtotal, taxable = [], Decimal("0"), Decimal("0")
        for sku, qty in items:
            p = self.catalog.get_sku(sku)
            line_total = money(p.list_price * qty)
            lines.append({"sku": sku, "qty": qty, "unit_price": fmt(p.list_price), "line_total": fmt(line_total)})
            subtotal += line_total
            if p.tax_code != "GROCERY":
                taxable += line_total
        subtotal = money(subtotal)

        # 2. Best non-stackable discount (loyalty competes with non-stackable coupons).
        promos = [self.promotions[c.upper()] for c in coupons if c.upper() in self.promotions]
        unknown = [c for c in coupons if c.upper() not in self.promotions]
        if unknown:
            raise AgentError("INVALID_COUPON", f"unknown coupons {unknown}", f"Sorry, {unknown[0]} isn't a valid code.")
        candidates: list[tuple[Decimal, str]] = [(Decimal("0"), "NONE")]
        loyalty_pct = LOYALTY_PERCENT.get(loyalty_tier, Decimal("0"))
        if loyalty_pct:
            candidates.append((money(subtotal * loyalty_pct / 100), f"LOYALTY_{loyalty_tier}"))
        skipped = []
        for promo in promos:
            if subtotal < promo.min_subtotal:
                skipped.append(promo.code)
                continue
            if not promo.stackable and promo.kind == "PERCENT":
                candidates.append((money(subtotal * promo.value / 100), promo.code))
            elif not promo.stackable and promo.kind == "FIXED":
                candidates.append((min(money(promo.value), subtotal), promo.code))
        best_amount, best_code = max(candidates, key=lambda c: (c[0], c[1]))
        after_best = subtotal - best_amount

        # 3. Stackable promotions on top, in code order for determinism.
        stack_discount, free_shipping, applied = Decimal("0"), False, []
        for promo in sorted((p for p in promos if p.stackable and p.code not in skipped), key=lambda p: p.code):
            if promo.kind == "FREE_SHIPPING":
                free_shipping = True
            elif promo.kind == "FIXED":
                stack_discount += min(money(promo.value), after_best - stack_discount)
            elif promo.kind == "PERCENT":
                stack_discount += money((after_best - stack_discount) * promo.value / 100)
            applied.append(promo.code)
        net = money(after_best - stack_discount)

        # 4. Tax on the post-discount price; GROCERY lines are exempt.
        rate = TAX_RATES.get(region, TAX_RATES["DEFAULT"])
        taxable_net = money(net * taxable / subtotal) if subtotal else Decimal("0")
        tax = money(taxable_net * rate)
        fee = money("0") if free_shipping else money(delivery_fee)
        total = money(net + tax + fee)

        # 5. Signed snapshot.
        expires = self.clock.now() + timedelta(seconds=SNAPSHOT_TTL_SECONDS)
        payload = {"v": 1, "n": next(self._nonce), "session_id": session_id, "customer_id": customer_id,
                   "items": [[sku, qty] for sku, qty in items], "total": fmt(total), "currency": "USD",
                   "expires_at": iso(expires)}
        explanation = (f"Applied {best_code} as the best non-stackable discount."
                       if best_code != "NONE" else "No non-stackable discount applied.")
        if applied:
            explanation += f" Stacked: {', '.join(applied)}."
        if skipped:
            explanation += f" Not eligible (minimum spend): {', '.join(skipped)}."
        return {
            "status": "OK",
            "price_version_id": self._sign(payload),
            "cart_total": fmt(total),
            "breakdown": {"lines": lines, "subtotal": fmt(subtotal), "best_discount": best_code,
                          "best_discount_amount": fmt(best_amount), "stacked": applied,
                          "stacked_discount_amount": fmt(stack_discount), "net": fmt(net),
                          "tax_rate": str(rate), "tax": fmt(tax), "delivery_fee": fmt(fee), "total": fmt(total)},
            "explanation": explanation,
            "expires_at": iso(expires),
            "snapshot": {"items": payload["items"], "total": payload["total"], "expires_at": payload["expires_at"]},
        }

    # Snapshot tokens: "pv.<base64 payload>.<hmac>". Payment verifies them; a tampered
    # total or an edited token fails the signature check.
    def _sign(self, payload: dict) -> str:
        body = base64.urlsafe_b64encode(json.dumps(payload, sort_keys=True).encode()).decode().rstrip("=")
        sig = hmac.new(self._secret, body.encode(), hashlib.sha256).hexdigest()
        return f"pv.{body}.{sig}"

    def verify_snapshot(self, token: str) -> dict:
        try:
            prefix, body, sig = token.split(".")
            assert prefix == "pv"
            expected = hmac.new(self._secret, body.encode(), hashlib.sha256).hexdigest()
            assert hmac.compare_digest(sig, expected)
            payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        except Exception:
            raise AgentError("PRICE_SNAPSHOT_INVALID", "price_version_id failed signature check",
                             "Something went wrong with your quote. Please review your cart again.") from None
        if self.clock.now() > datetime.strptime(payload["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=self.clock.now().tzinfo):
            raise AgentError("PRICE_SNAPSHOT_EXPIRED", "price snapshot expired",
                             "Your price quote expired. Let me refresh it.", retryable=True)
        return payload


# --------------------------------------------------------------------------- Payment


@dataclass
class Transaction:
    transaction_id: str
    customer_id: str
    amount: Decimal
    price_version_id: str
    status: str                 # APPROVED | PENDING
    refunded: Decimal = Decimal("0")


class PaymentAgent:
    VELOCITY_LIMIT = 3            # charge attempts per customer per minute

    def __init__(self, clock: Clock, pricing: PricingAgent, idem: IdempotencyStore) -> None:
        self.clock = clock
        self.pricing = pricing
        self.idem = idem
        self.ledger: dict[str, Transaction] = {}
        self.refunds: list[dict] = []
        self._attempts: dict[str, list[datetime]] = {}
        self._ids = itertools.count(1)
        self._keys: dict[str, str] = {}   # idempotency_key -> scope, for status_by_idempotency

    def charge(self, amount: str, payment_token: str, price_version_id: str, customer_id: str,
               idempotency_key: str) -> dict:
        request = {"amount": amount, "payment_token": payment_token, "pv": price_version_id, "customer_id": customer_id}
        cached = self.idem.lookup("payment.charge", idempotency_key, request)
        if cached is not None:
            return cached
        now = self.clock.now()
        recent = [t for t in self._attempts.get(customer_id, []) if now - t < timedelta(minutes=1)]
        recent.append(now)
        self._attempts[customer_id] = recent
        if len(recent) > self.VELOCITY_LIMIT:
            raise AgentError("VELOCITY_LIMIT", f"{len(recent)} charge attempts in 60s",
                             "For your security, I've paused payments. A team member will help you.")
        if not payment_token.startswith("tok_"):
            raise AgentError("INVALID_PAYMENT_TOKEN", "payment_token is not a vault token",
                             "Please re-enter your payment method.")
        snapshot = self.pricing.verify_snapshot(price_version_id)
        if snapshot["customer_id"] != customer_id:
            raise AgentError("PRICE_SNAPSHOT_INVALID", "snapshot belongs to another customer",
                             "Something went wrong with your quote. Please review your cart again.")
        if money(amount) != money(snapshot["total"]):
            raise AgentError("AMOUNT_MISMATCH", f"amount {amount} != snapshot total {snapshot['total']}",
                             "The amount didn't match your quote, so nothing was charged.")
        if payment_token == "tok_decline":
            raise AgentError("PAYMENT_DECLINED", "provider declined the card",
                             "Your card was declined. Please try another payment method.")
        tx_id = f"tx-{next(self._ids):04d}"
        status = "PENDING" if payment_token == "tok_timeout" else "APPROVED"
        self.ledger[tx_id] = Transaction(tx_id, customer_id, money(amount), price_version_id, status)
        result = {"status": status, "transaction_id": tx_id, "amount": fmt(money(amount))}
        self.idem.save("payment.charge", idempotency_key, request, result)
        self._keys[idempotency_key] = "payment.charge"
        return result

    def status_by_idempotency(self, idempotency_key: str) -> dict:
        scope = self._keys.get(idempotency_key)
        if scope is None:
            return {"status": "UNKNOWN"}
        return self.idem.peek(scope, idempotency_key) or {"status": "UNKNOWN"}

    def refund(self, transaction_id: str, idempotency_key: str, amount: str | None = None) -> dict:
        request = {"transaction_id": transaction_id, "amount": amount}
        cached = self.idem.lookup("payment.refund", idempotency_key, request)
        if cached is not None:
            return cached
        tx = self.ledger.get(transaction_id)
        if tx is None or tx.status != "APPROVED":
            raise AgentError("NOT_REFUNDABLE", f"{transaction_id} is not an approved charge",
                             "I couldn't process that refund. A team member will follow up.")
        value = money(amount) if amount is not None else tx.amount - tx.refunded
        if value <= 0 or tx.refunded + value > tx.amount:
            raise AgentError("REFUND_EXCEEDS_CHARGE", f"refund {value} exceeds remaining {tx.amount - tx.refunded}",
                             "That refund is larger than the original charge.")
        tx.refunded += value
        refund_id = f"rf-{len(self.refunds) + 1:04d}"
        self.refunds.append({"refund_id": refund_id, "transaction_id": transaction_id, "amount": value})
        result = {"status": "REFUNDED", "refund_id": refund_id, "transaction_id": transaction_id, "amount": fmt(value)}
        self.idem.save("payment.refund", idempotency_key, request, result)
        return result


# --------------------------------------------------------------------------- Order

ORDER_FLOW = {"CREATED": {"PICKING", "CANCELLED"}, "PICKING": {"OUT_FOR_DELIVERY", "CANCELLED"},
              "OUT_FOR_DELIVERY": {"DELIVERED"}, "DELIVERED": set(), "CANCELLED": set()}


@dataclass
class OrderRecord:
    order_id: str
    customer_id: str
    line_items: tuple
    total: Decimal
    transaction_id: str
    price_version_id: str
    status: str = "CREATED"
    history: list = field(default_factory=list)


class OrderAgent:
    def __init__(self, clock: Clock, idem: IdempotencyStore) -> None:
        self.clock = clock
        self.idem = idem
        self.orders: dict[str, OrderRecord] = {}
        self._ids = itertools.count(1001)

    def create_order(self, customer_id: str, price_snapshot: dict, price_version_id: str,
                     reservation_check: dict, payment_record: dict, idempotency_key: str) -> dict:
        """Triple check: reservations still active, payment approved, amount equals the signed quote."""
        request = {"customer_id": customer_id, "pv": price_version_id, "tx": payment_record.get("transaction_id")}
        cached = self.idem.lookup("order.create", idempotency_key, request)
        if cached is not None:
            return cached
        if not reservation_check.get("all_active"):
            raise AgentError("CONFLICT", f"reservations expired before order creation: {reservation_check.get('expired')}",
                             "Your items were released before we could finish, so I'm refunding your payment.")
        if payment_record.get("status") != "APPROVED":
            raise AgentError("VALIDATION_ERROR", "payment not approved", "Your payment hasn't gone through yet.")
        if money(payment_record["amount"]) != money(price_snapshot["total"]):
            raise AgentError("VALIDATION_ERROR", "charged amount differs from snapshot total",
                             "There was a problem confirming your order. A team member will follow up.")
        oid = f"ord-{next(self._ids)}"
        rec = OrderRecord(oid, customer_id, tuple(tuple(i) for i in price_snapshot["items"]),
                          money(price_snapshot["total"]), payment_record["transaction_id"], price_version_id)
        rec.history.append(("CREATED", iso(self.clock.now())))
        self.orders[oid] = rec
        result = {"status": "CREATED", "order_id": oid, "total": fmt(rec.total)}
        self.idem.save("order.create", idempotency_key, request, result)
        return result

    def update_state(self, order_id: str, new_status: str) -> dict:
        rec = self.get(order_id)
        if new_status not in ORDER_FLOW[rec.status]:
            raise AgentError("INVALID_TRANSITION", f"{rec.status} -> {new_status} not allowed",
                             "That order can't be changed that way.")
        rec.status = new_status
        rec.history.append((new_status, iso(self.clock.now())))
        return {"status": "OK", "order_id": order_id, "order_status": new_status}

    def get(self, order_id: str) -> OrderRecord:
        try:
            return self.orders[order_id]
        except KeyError:
            raise AgentError("NOT_FOUND", f"unknown order {order_id}", "I couldn't find that order.") from None

    def get_order(self, order_id: str, customer_id: str) -> dict:
        rec = self.get(order_id)
        if rec.customer_id != customer_id:   # never reveal another customer's order
            raise AgentError("NOT_FOUND", f"order {order_id} not owned by {customer_id}", "I couldn't find that order.")
        return {"status": "OK", "order_id": order_id, "order_status": rec.status, "total": fmt(rec.total)}


# --------------------------------------------------------------------------- Staff & HR


@dataclass
class StaffAgent:
    tickets: list[dict] = field(default_factory=list)

    def assign_ticket(self, session_id: str, reason: str, trace_id: str) -> dict:
        ticket = {"ticket_id": f"tkt-{len(self.tickets) + 1:03d}", "session_id": session_id,
                  "reason": reason, "trace_id": trace_id, "status": "OPEN"}
        self.tickets.append(ticket)
        return {"status": "ASSIGNED", "ticket_id": ticket["ticket_id"]}

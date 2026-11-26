"""End-to-end tests of the Orchestrator and the LangGraph checkout path."""
from decimal import Decimal

from citymart import build_store

HAPPY_PATH = [
    "customer_profile_agent.get_profile",
    "inventory_agent.validate_reservations",
    "delivery_agent.estimate",
    "pricing_agent.compute_cart",
    "payment_agent.charge",
    "inventory_agent.validate_reservations",
    "order_agent.create_order",
    "inventory_agent.commit",
]


def store_with(*turns, customer="C001", **kw):
    store = build_store(**kw)
    for t in turns:
        store.handle("s", customer, t)
    return store


def test_happy_path_follows_the_documented_call_order():
    store = store_with("add 2 milk", "I need a loaf of bread")
    turn = store.handle("s", "C001", "checkout")
    assert turn.status == "ORDER_CONFIRMED"
    assert turn.tool_calls == HAPPY_PATH
    s = store.s
    assert s.inventory.stock["MILK-01"].on_hand == 38          # committed
    assert s.cart.active_lines("s") == []
    tx = next(iter(s.payment.ledger.values()))
    order = next(iter(s.orders.orders.values()))
    assert tx.amount == order.total                            # charged exactly what was quoted
    assert s.audit.verify_chain()


def test_expired_hold_stops_checkout_before_any_charge():
    store = store_with("add 2 milk")
    store.s.clock.advance(901)
    turn = store.handle("s", "C001", "checkout")
    assert turn.status == "RESERVATION_EXPIRED"
    assert "payment_agent.charge" not in turn.tool_calls
    assert store.s.payment.ledger == {}
    assert store.s.cart.get_cart("s")["items"][0]["status"] == "EXPIRED"


def test_hold_expiring_after_payment_triggers_refund_and_no_order():
    store = store_with("add 2 milk")
    store.faults["expire_after_charge"] = True
    turn = store.handle("s", "C001", "checkout")
    assert turn.status == "REFUNDED_CONFLICT"
    assert turn.tool_calls[-1] == "payment_agent.refund"
    tx = next(iter(store.s.payment.ledger.values()))
    assert tx.refunded == tx.amount
    assert store.s.orders.orders == {}
    assert store.s.inventory.stock["MILK-01"].on_hand == 40    # nothing deducted


def test_tampered_amount_is_never_charged():
    store = store_with("add 2 milk")
    store.faults["tamper_amount"] = True
    turn = store.handle("s", "C001", "checkout")
    assert turn.status == "AMOUNT_MISMATCH"
    assert store.s.payment.ledger == {}


def test_network_retry_does_not_double_charge():
    store = store_with("add 2 milk")
    store.faults["duplicate_charge"] = True
    turn = store.handle("s", "C001", "checkout")
    assert turn.status == "ORDER_CONFIRMED"
    assert turn.tool_calls.count("payment_agent.charge") == 2
    assert len(store.s.payment.ledger) == 1


def test_customer_outside_radius_is_not_charged():
    store = store_with("add 2 milk", customer="C003")
    turn = store.handle("s", "C003", "checkout")
    assert turn.status == "UNSERVICEABLE"
    assert store.s.payment.ledger == {}


def test_three_failed_checkouts_escalate_to_a_human():
    store = store_with("add 2 milk", customer="C004")       # card always declined
    statuses = [store.handle("s", "C004", "checkout").status for _ in range(3)]
    assert statuses == ["PAYMENT_DECLINED", "PAYMENT_DECLINED", "ESCALATED"]
    assert len(store.s.staff.tickets) == 1


def test_pending_payment_checks_status_and_creates_no_order():
    store = store_with("add 2 milk")
    store.s.profiles.profiles["C001"].payment_token = "tok_timeout"
    turn = store.handle("s", "C001", "checkout")
    assert turn.status == "PAYMENT_PENDING"
    assert turn.tool_calls[-1] == "payment_agent.status_by_idempotency"
    assert store.s.orders.orders == {}


def test_card_number_in_chat_never_reaches_the_audit_log():
    store = build_store()
    turn = store.handle("s", "C001", "add milk, my card is 4111 1111 1111 1111")
    assert turn.pii_redacted and turn.status == "OK"
    ledger = " ".join(r.sanitized_payload for r in store.s.audit.query())
    assert "4111 1111 1111 1111" not in ledger and "4111111111111111" not in ledger


def test_out_of_scope_and_ambiguous_requests_touch_no_agent():
    store = build_store()
    assert store.handle("s", "C001", "write me a poem about the sea").status == "REFUSED"
    turn = store.handle("s", "C001", "add it")
    assert turn.status == "CLARIFY" and turn.tool_calls == []


def test_coupon_applies_best_deal_at_checkout():
    store = store_with("add 4 coffee", "use code SUMMER20", "also apply SAVE5")
    turn = store.handle("s", "C001", "checkout")
    assert turn.status == "ORDER_CONFIRMED"
    order = next(iter(store.s.orders.orders.values()))
    # 45.96 subtotal - 9.19 (SUMMER20 beats GOLD 5%) - 5.00 (SAVE5 stacks) = 31.77; coffee is tax-exempt.
    assert order.total == Decimal("31.77") + _fee(store, turn.trace_id)


def _fee(store, trace_id):
    import json
    for rec in store.s.audit.query(trace_id):
        if rec.action_type == "estimate.result":
            return Decimal(json.loads(rec.sanitized_payload)["fee"])
    raise AssertionError("no delivery estimate")


def test_checkout_graph_renders_as_mermaid():
    from citymart.orchestrator import mermaid
    diagram = mermaid(build_store())
    for node in ("validate_reservations", "compute_price", "charge", "create_order", "commit", "refund"):
        assert node in diagram

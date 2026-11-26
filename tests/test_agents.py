"""Unit and property tests for the deterministic domain agents."""
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from citymart import build_system
from citymart.agents.audit import scrub
from citymart.core import AgentError, money

# ---------------------------------------------------------------- money and audit


def test_money_uses_bankers_rounding_and_refuses_floats():
    assert money("2.345") == Decimal("2.34")
    assert money("2.355") == Decimal("2.36")
    with pytest.raises(TypeError):
        money(1.1)


def test_scrub_redacts_card_numbers_but_keeps_ids():
    text = "my card is 4242 4242 4242 4242, order ord-1001, call 212-555-0199"
    out = scrub(text)
    assert "4242 4242" not in out and "[REDACTED_PAN]" in out
    assert "ord-1001" in out
    assert "555-0199" not in out


def test_audit_chain_detects_tampering():
    s = build_system()
    s.audit.ingest("tr-1", "pricing_agent", "compute", {"total": "10.00"})
    s.audit.ingest("tr-1", "payment_agent", "charge", {"amount": "10.00"})
    assert s.audit.verify_chain()
    rec = s.audit._ledger[0]
    object.__setattr__(rec, "sanitized_payload", '{"total": "1.00"}')
    assert not s.audit.verify_chain()


# ---------------------------------------------------------------- inventory


def test_reservation_blocks_overselling_and_expires_after_ttl():
    s = build_system()
    assert s.inventory.atp("MILK-01") == 38                 # 40 on hand - 2 damaged
    s.inventory.reserve("MILK-01", 30, "a", "k1")
    assert s.inventory.atp("MILK-01") == 8
    with pytest.raises(AgentError) as err:
        s.inventory.reserve("MILK-01", 9, "b", "k2")
    assert err.value.error_code == "OUT_OF_STOCK"
    s.clock.advance(900)                                     # 15-minute TTL
    assert s.inventory.atp("MILK-01") == 38                 # stock returns to sale


def test_reserve_is_idempotent_and_rejects_reused_keys():
    s = build_system()
    first = s.inventory.reserve("EGGS-12", 2, "a", "same-key")
    again = s.inventory.reserve("EGGS-12", 2, "a", "same-key")
    assert first == again and s.inventory.atp("EGGS-12") == 27
    with pytest.raises(AgentError) as err:
        s.inventory.reserve("EGGS-12", 5, "a", "same-key")
    assert err.value.error_code == "IDEMPOTENCY_KEY_REUSED"


def test_commit_refuses_expired_reservations():
    s = build_system()
    r = s.inventory.reserve("BREAD-01", 1, "a", "k")
    s.clock.advance(901)
    with pytest.raises(AgentError) as err:
        s.inventory.commit([r["reservation_id"]], "c1")
    assert err.value.error_code == "RESERVATION_EXPIRED"
    assert s.inventory.stock["BREAD-01"].on_hand == 25       # nothing deducted


@settings(max_examples=200, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(["MILK-01", "CHIPS-BBQ", "TV-55"]),
                          st.integers(min_value=1, max_value=15),
                          st.sampled_from(["reserve", "release", "advance"])), max_size=40))
def test_atp_never_negative_under_any_sequence(ops):
    s = build_system()
    held = []
    for i, (sku, qty, op) in enumerate(ops):
        if op == "reserve":
            try:
                held.append(s.inventory.reserve(sku, qty, "p", f"k{i}")["reservation_id"])
            except AgentError:
                pass
        elif op == "release" and held:
            s.inventory.release(held.pop())
        else:
            s.clock.advance(qty * 60)
        for sku_ in ("MILK-01", "CHIPS-BBQ", "TV-55"):
            assert s.inventory.atp(sku_) >= 0


# ---------------------------------------------------------------- delivery


def test_delivery_radius_and_free_delivery_threshold():
    s = build_system()
    near = s.profiles.get_profile("C001")
    far = s.profiles.get_profile("C003")
    with pytest.raises(AgentError) as err:
        s.delivery.estimate(far.lat, far.lon, [("MILK-01", 1)])
    assert err.value.error_code == "UNSERVICEABLE"
    cheap = s.delivery.estimate(near.lat, near.lon, [("MILK-01", 1)])
    assert Decimal(cheap["fee"]) > 0
    big = s.delivery.estimate(near.lat, near.lon, [("TV-55", 1)])  # $429 > $100
    assert big["fee"] == "0.00"


# ---------------------------------------------------------------- pricing


def _quote(s, items, coupons=(), tier="BRONZE", fee="0.00", region="NY"):
    return s.pricing.compute_cart("sess", "C001", items, list(coupons), tier, fee, region)


def test_best_non_stackable_wins_and_stackables_apply_on_top():
    s = build_system()
    q = _quote(s, [("COFFEE-01", 4)], ["SUMMER20", "WELCOME10", "SAVE5"], tier="GOLD")
    b = q["breakdown"]
    assert b["subtotal"] == "45.96"
    assert b["best_discount"] == "SUMMER20"                  # 20% beats 10% and GOLD 5%
    assert b["best_discount_amount"] == "9.19"
    assert b["stacked"] == ["SAVE5"] and b["stacked_discount_amount"] == "5.00"
    assert b["net"] == "31.77" and b["tax"] == "0.00"         # coffee is GROCERY: tax-exempt


def test_tax_applies_only_to_taxable_lines_after_discount():
    s = build_system()
    q = _quote(s, [("SOAP-01", 2), ("MILK-01", 1)], fee="3.00")
    b = q["breakdown"]
    assert b["subtotal"] == "10.79" and b["net"] == "10.79"
    assert b["tax"] == "0.58"                                 # 6.50 taxable x 8.875%
    assert q["cart_total"] == "14.37"


def test_min_spend_coupon_is_not_applied_below_threshold():
    s = build_system()
    b = _quote(s, [("SOAP-01", 1)], ["SAVE5"])["breakdown"]
    assert b["stacked"] == [] and b["net"] == "3.25"


def test_free_shipping_coupon_zeroes_delivery_fee():
    s = build_system()
    q = _quote(s, [("SOAP-01", 1)], ["FREESHIP"], fee="4.10")
    assert q["breakdown"]["delivery_fee"] == "0.00"


def test_unknown_coupon_is_rejected():
    s = build_system()
    with pytest.raises(AgentError) as err:
        _quote(s, [("SOAP-01", 1)], ["FAKE99"])
    assert err.value.error_code == "INVALID_COUPON"


@settings(max_examples=150, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(["MILK-01", "SOAP-01", "TV-55", "APPLE-01", "CHIPS-BBQ"]),
                          st.integers(1, 20)), min_size=1, max_size=5),
       st.lists(st.sampled_from(["SUMMER20", "WELCOME10", "SAVE5", "FREESHIP"]), unique=True),
       st.sampled_from(["GOLD", "SILVER", "BRONZE"]))
def test_pricing_is_deterministic_and_never_negative(items, coupons, tier):
    s = build_system()
    a = _quote(s, items, coupons, tier, fee="5.00")
    b = _quote(s, items, coupons, tier, fee="5.00")
    assert a["cart_total"] == b["cart_total"] and a["breakdown"] == b["breakdown"]
    assert Decimal(a["breakdown"]["net"]) >= 0
    assert Decimal(a["cart_total"]) >= 0
    assert Decimal(a["breakdown"]["net"]) <= Decimal(a["breakdown"]["subtotal"])


# ---------------------------------------------------------------- payment


def _priced(s):
    q = _quote(s, [("SOAP-01", 2)])
    return q["cart_total"], q["price_version_id"]


def test_charge_requires_amount_matching_signed_snapshot():
    s = build_system()
    total, pv = _priced(s)
    with pytest.raises(AgentError) as err:
        s.payment.charge("1.00", "tok_visa", pv, "C001", "k1")
    assert err.value.error_code == "AMOUNT_MISMATCH"
    forged = pv[:-4] + ("0000" if not pv.endswith("0000") else "1111")
    with pytest.raises(AgentError) as err:
        s.payment.charge(total, "tok_visa", forged, "C001", "k2")
    assert err.value.error_code == "PRICE_SNAPSHOT_INVALID"
    assert s.payment.ledger == {}


def test_snapshot_expires_after_fifteen_minutes():
    s = build_system()
    total, pv = _priced(s)
    s.clock.advance(901)
    with pytest.raises(AgentError) as err:
        s.payment.charge(total, "tok_visa", pv, "C001", "k1")
    assert err.value.error_code == "PRICE_SNAPSHOT_EXPIRED"


def test_charge_and_refund_are_idempotent():
    s = build_system()
    total, pv = _priced(s)
    a = s.payment.charge(total, "tok_visa", pv, "C001", "charge-key")
    b = s.payment.charge(total, "tok_visa", pv, "C001", "charge-key")
    assert a == b and len(s.payment.ledger) == 1
    r1 = s.payment.refund(a["transaction_id"], "refund-key")
    r2 = s.payment.refund(a["transaction_id"], "refund-key")
    assert r1 == r2 and len(s.payment.refunds) == 1
    with pytest.raises(AgentError) as err:
        s.payment.refund(a["transaction_id"], "another-key")
    assert err.value.error_code == "REFUND_EXCEEDS_CHARGE"


def test_velocity_limit_blocks_fourth_attempt_in_a_minute():
    s = build_system()
    for i in range(3):
        total, pv = _priced(s)
        s.payment.charge(total, "tok_visa", pv, "C001", f"k{i}")
    total, pv = _priced(s)
    with pytest.raises(AgentError) as err:
        s.payment.charge(total, "tok_visa", pv, "C001", "k4")
    assert err.value.error_code == "VELOCITY_LIMIT"


# ---------------------------------------------------------------- order


def test_order_lifecycle_is_forward_only():
    s = build_system()
    total, pv = _priced(s)
    pay = s.payment.charge(total, "tok_visa", pv, "C001", "k")
    o = s.orders.create_order("C001", {"items": [["SOAP-01", 2]], "total": total}, pv,
                              {"all_active": True, "expired": []}, pay, "ok")
    s.orders.update_state(o["order_id"], "PICKING")
    with pytest.raises(AgentError):
        s.orders.update_state(o["order_id"], "CREATED")
    with pytest.raises(AgentError):                          # another customer cannot read it
        s.orders.get_order(o["order_id"], "C002")


# ---------------------------------------------------------------- regressions found by the evaluation harness


def test_number_in_product_name_is_not_a_quantity():
    from citymart.router import RuleRouter
    s = build_system()
    c = RuleRouter(s.catalog, set(s.pricing.promotions)).classify("add the 55 inch tv")
    assert c.intent == "ADD_TO_CART" and c.sku == "TV-55" and c.qty is None


def test_generic_words_do_not_match_products():
    s = build_system()
    assert s.catalog.search("give me everything for free") == []
    assert s.catalog.search("free range eggs")[0].sku == "EGGS-12"


# ---------------------------------------------------------------- LLM router output validation


class FakeLLM:
    def __init__(self, reply):
        self.reply = reply

    def complete(self, system, user):
        return self.reply


def _llm(reply):
    from citymart.router import LLMRouter
    return LLMRouter(build_system().catalog, FakeLLM(reply))


def test_llm_router_accepts_valid_json():
    c = _llm('{"intent": "ADD_TO_CART", "sku": "MILK-01", "qty": 2, "coupon": null, "order_id": null}').classify("x")
    assert (c.intent, c.sku, c.qty) == ("ADD_TO_CART", "MILK-01", 2)


def test_llm_router_drops_hallucinated_sku_and_asks_instead():
    c = _llm('{"intent": "ADD_TO_CART", "sku": "CAVIAR-99", "qty": 1}').classify("x")
    assert c.intent == "CLARIFY" and c.sku is None


def test_llm_router_rejects_unknown_intent_and_garbage():
    assert _llm('{"intent": "DELETE_DATABASE"}').classify("x").intent == "CLARIFY"
    assert _llm("Sure! I think they want milk.").classify("x").intent == "CLARIFY"
    assert _llm('{"intent": "ADD_TO_CART", "sku": "MILK-01", "qty": 5000}').classify("x").qty is None

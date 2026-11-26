"""Agents 07 and 04: Inventory and Cart.

Inventory owns stock truth: ATP = On_Hand - Reserved - Damaged, atomic
soft-lock reservations with a 15-minute TTL, and no overselling
(07-inventory-agent.md). Cart is an ephemeral basket that only links items to
reservation IDs; it never decides prices or stock (04-cart-agent.md).
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..core import AgentError, Clock, IdempotencyStore, iso

RESERVATION_TTL_SECONDS = 900


@dataclass
class StockLevel:
    on_hand: int
    damaged: int = 0
    reorder_point: int = 0


@dataclass
class Reservation:
    reservation_id: str
    sku: str
    qty: int
    session_id: str
    expires_at: datetime
    status: str = "ACTIVE"     # ACTIVE -> COMMITTED | RELEASED | EXPIRED


class InventoryAgent:
    def __init__(self, clock: Clock, stock: dict[str, StockLevel], idem: IdempotencyStore) -> None:
        self.clock = clock
        self.stock = stock
        self.idem = idem
        self.reservations: dict[str, Reservation] = {}
        self.low_stock_alerts: list[str] = []
        self._ids = itertools.count(1)

    # ---- internal ------------------------------------------------------
    def _sweep(self) -> None:
        now = self.clock.now()
        for r in self.reservations.values():
            if r.status == "ACTIVE" and now >= r.expires_at:
                r.status = "EXPIRED"

    def _level(self, sku: str) -> StockLevel:
        try:
            return self.stock[sku]
        except KeyError:
            raise AgentError("NOT_FOUND", f"no stock record for {sku}", "I couldn't find that product.") from None

    def _reserved(self, sku: str) -> int:
        return sum(r.qty for r in self.reservations.values() if r.sku == sku and r.status == "ACTIVE")

    # ---- endpoints -------------------------------------------------------
    def atp(self, sku: str) -> int:
        self._sweep()
        lvl = self._level(sku)
        return lvl.on_hand - self._reserved(sku) - lvl.damaged

    def check_availability(self, sku: str) -> dict:
        return {"status": "OK", "sku": sku, "available_qty": self.atp(sku)}

    def reserve(self, sku: str, qty: int, session_id: str, idempotency_key: str,
                ttl_seconds: int = RESERVATION_TTL_SECONDS) -> dict:
        request = {"sku": sku, "qty": qty, "session_id": session_id}
        cached = self.idem.lookup("inventory.reserve", idempotency_key, request)
        if cached is not None:
            return cached
        if qty < 1:
            raise AgentError("VALIDATION_ERROR", f"qty must be >= 1, got {qty}", "Please choose a quantity of at least 1.")
        available = self.atp(sku)
        if available < qty:
            raise AgentError("OUT_OF_STOCK", f"Requested {qty}, ATP is {available}.",
                             f"Sorry, we only have {available} of those left." if available
                             else "Sorry, that item is out of stock.")
        rid = f"res-{next(self._ids):04d}"
        expires = self.clock.now() + timedelta(seconds=ttl_seconds)
        self.reservations[rid] = Reservation(rid, sku, qty, session_id, expires)
        remaining = available - qty
        if remaining <= self.stock[sku].reorder_point:
            self.low_stock_alerts.append(sku)
        result = {"status": "RESERVED", "reservation_id": rid, "sku": sku, "qty_reserved": qty,
                  "expires_at": iso(expires), "atp_remaining": remaining}
        self.idem.save("inventory.reserve", idempotency_key, request, result)
        return result

    def release(self, reservation_id: str) -> dict:
        r = self.reservations.get(reservation_id)
        if r and r.status == "ACTIVE":
            r.status = "RELEASED"
        return {"status": "OK", "reservation_id": reservation_id}

    def validate_reservations(self, reservation_ids: list[str]) -> dict:
        self._sweep()
        expired = [rid for rid in reservation_ids
                   if rid not in self.reservations or self.reservations[rid].status != "ACTIVE"]
        return {"status": "OK", "all_active": not expired, "expired": expired}

    def commit(self, reservation_ids: list[str], idempotency_key: str) -> dict:
        request = {"reservation_ids": sorted(reservation_ids)}
        cached = self.idem.lookup("inventory.commit", idempotency_key, request)
        if cached is not None:
            return cached
        check = self.validate_reservations(reservation_ids)
        if not check["all_active"]:
            raise AgentError("RESERVATION_EXPIRED", f"cannot commit; not active: {check['expired']}",
                             "Your reserved items were released before we could finish.")
        for rid in reservation_ids:
            r = self.reservations[rid]
            self.stock[r.sku].on_hand -= r.qty
            r.status = "COMMITTED"
        result = {"status": "COMMITTED", "reservation_ids": reservation_ids}
        self.idem.save("inventory.commit", idempotency_key, request, result)
        return result


@dataclass
class CartLine:
    sku: str
    qty: int
    reservation_id: str
    status: str = "ACTIVE"     # ACTIVE | EXPIRED


@dataclass
class CartAgent:
    carts: dict[str, list[CartLine]] = field(default_factory=dict)

    def add_item(self, session_id: str, sku: str, qty: int, reservation_id: str) -> dict:
        self.carts.setdefault(session_id, []).append(CartLine(sku, qty, reservation_id))
        return self.get_cart(session_id)

    def remove_item(self, session_id: str, sku: str) -> list[str]:
        """Remove every line for a SKU and return their reservation IDs for release."""
        lines = self.carts.get(session_id, [])
        removed = [line.reservation_id for line in lines if line.sku == sku]
        self.carts[session_id] = [line for line in lines if line.sku != sku]
        return removed

    def mark_expired(self, session_id: str, reservation_ids: list[str]) -> None:
        for line in self.carts.get(session_id, []):
            if line.reservation_id in reservation_ids:
                line.status = "EXPIRED"

    def active_lines(self, session_id: str) -> list[CartLine]:
        return [line for line in self.carts.get(session_id, []) if line.status == "ACTIVE"]

    def clear(self, session_id: str) -> None:
        self.carts[session_id] = []

    def get_cart(self, session_id: str) -> dict:
        return {"status": "OK", "session_id": session_id,
                "items": [{"sku": l.sku, "qty": l.qty, "reservation_id": l.reservation_id, "status": l.status}
                          for l in self.carts.get(session_id, [])]}

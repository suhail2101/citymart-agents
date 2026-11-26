"""Wire the agents together into one runnable store."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from .agents.audit import AuditAgent
from .agents.catalog import (CatalogAgent, CustomerProfileAgent, NavigationAgent, default_catalog,
                             default_customers)
from .agents.commerce import DeliveryAgent, OrderAgent, PaymentAgent, PricingAgent, StaffAgent
from .agents.inventory import CartAgent, InventoryAgent, StockLevel
from .core import IdempotencyStore, ManualClock
from .orchestrator import Orchestrator
from .router import Router, RuleRouter

DEFAULT_STOCK = {
    "MILK-01": (40, 2, 10), "BREAD-01": (25, 0, 5), "EGGS-12": (30, 1, 8), "APPLE-01": (200, 5, 40),
    "BANANA-01": (60, 0, 15), "CHIPS-BBQ": (3, 0, 5), "COFFEE-01": (15, 0, 4), "SOAP-01": (50, 0, 10),
    "BATT-AA": (0, 0, 5), "TV-55": (4, 1, 1),
}


@dataclass
class System:
    clock: ManualClock
    audit: AuditAgent
    catalog: CatalogAgent
    profiles: CustomerProfileAgent
    navigation: NavigationAgent
    inventory: InventoryAgent
    cart: CartAgent
    delivery: DeliveryAgent
    pricing: PricingAgent
    payment: PaymentAgent
    orders: OrderAgent
    staff: StaffAgent


def build_system(stock_overrides: dict[str, int] | None = None) -> System:
    clock = ManualClock()
    idem = IdempotencyStore(clock, retention=timedelta(days=30))   # open item in docs/decisions.md
    catalog = CatalogAgent(default_catalog())
    stock = {sku: StockLevel(on_hand, damaged, rop) for sku, (on_hand, damaged, rop) in DEFAULT_STOCK.items()}
    for sku, on_hand in (stock_overrides or {}).items():
        stock[sku].on_hand = on_hand
    pricing = PricingAgent(clock, catalog, secret=b"demo-signing-key-not-for-production")
    return System(
        clock=clock,
        audit=AuditAgent(clock),
        catalog=catalog,
        profiles=CustomerProfileAgent(default_customers()),
        navigation=NavigationAgent(catalog),
        inventory=InventoryAgent(clock, stock, idem),
        cart=CartAgent(),
        delivery=DeliveryAgent(catalog),
        pricing=pricing,
        payment=PaymentAgent(clock, pricing, idem),
        orders=OrderAgent(clock, idem),
        staff=StaffAgent(),
    )


def build_store(router: Router | None = None, stock_overrides: dict[str, int] | None = None) -> Orchestrator:
    system = build_system(stock_overrides)
    router = router or RuleRouter(system.catalog, set(system.pricing.promotions))
    return Orchestrator(system, router)

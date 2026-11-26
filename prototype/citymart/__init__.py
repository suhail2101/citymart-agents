"""CityMart reference prototype: the checkout path of the 16-agent architecture.

Implemented agents: Orchestrator (01), Customer Profile (02), Catalog (03),
Cart (04), Navigation (05, locate only), Pricing (06), Inventory (07),
Payment (08), Order (09), Delivery (10), Staff & HR (12, tickets only) and
Audit (16). Returns, Procurement, Forecasting and Analytics remain
specification-only.
"""
from .system import build_store, build_system

__all__ = ["build_store", "build_system"]

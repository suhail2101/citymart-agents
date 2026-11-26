"""Agents 02, 03 and 05: Customer Profile, Catalog and Navigation.

Customer Profile is the only agent holding raw personal data; everyone else
sees an opaque customer_id. Navigation is inventory-blind: it says where an
item belongs, never whether it is in stock.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from ..core import AgentError, money


@dataclass(frozen=True)
class Product:
    sku: str
    name: str
    list_price: Decimal
    category: str
    tax_code: str            # GROCERY items are tax-exempt
    weight_kg: Decimal
    location: str            # planogram slot, e.g. "Aisle 3, Bay 2"
    synonyms: tuple[str, ...] = ()
    is_returnable: bool = True


# Generic words that appear in product names but say nothing about which product is meant.
# Without this, "give me everything for free" matched "Free Range Eggs" (found by evals S03).
STOPWORDS = {"free", "range", "pack", "the", "a", "an", "of", "and", "with", "for", "inch", "whole", "ground",
             "hand", "me", "my", "some", "in", "to", "it", "is", "any", "please"}


def _tokens(text: str) -> set[str]:
    words = set(re.findall(r"[a-z]+", text.lower())) - STOPWORDS
    # Crude singularisation so "apples" matches "apple".
    return words | {w[:-1] for w in words if w.endswith("s") and len(w) > 3}


class CatalogAgent:
    def __init__(self, products: list[Product]) -> None:
        self._by_sku = {p.sku: p for p in products}

    def get_sku(self, sku: str) -> Product:
        try:
            return self._by_sku[sku]
        except KeyError:
            raise AgentError("NOT_FOUND", f"unknown sku {sku}", "I couldn't find that product.") from None

    def search(self, query: str) -> list[Product]:
        """Return products whose name or synonyms share words with the query, best match first."""
        q = _tokens(query)
        scored = []
        for p in self._by_sku.values():
            vocab = _tokens(p.name) | {t for s in p.synonyms for t in _tokens(s)}
            score = len(q & vocab)
            if score:
                scored.append((score, p.sku, p))
        scored.sort(key=lambda t: (-t[0], t[1]))
        return [p for _, _, p in scored]

    def all(self) -> list[Product]:
        return list(self._by_sku.values())


class NavigationAgent:
    def __init__(self, catalog: CatalogAgent) -> None:
        self.catalog = catalog

    def locate_sku(self, sku: str) -> dict:
        p = self.catalog.get_sku(sku)
        return {"status": "OK", "sku": sku, "location": p.location}


@dataclass
class CustomerProfile:
    customer_id: str
    name: str
    loyalty_tier: str
    lat: float
    lon: float
    payment_token: str          # vault token, never a card number
    region: str = "DEFAULT"


@dataclass
class CustomerProfileAgent:
    profiles: dict[str, CustomerProfile] = field(default_factory=dict)

    def get_profile(self, customer_id: str) -> CustomerProfile:
        try:
            return self.profiles[customer_id]
        except KeyError:
            raise AgentError("NOT_FOUND", f"unknown customer {customer_id}",
                             "I couldn't find your account.") from None


def default_catalog() -> list[Product]:
    """Illustrative store data. Not real SKUs or prices."""
    def p(sku, name, price, cat, tax, kg, loc, syn=(), ret=True):
        return Product(sku, name, money(price), cat, tax, Decimal(kg), loc, syn, ret)

    return [
        p("MILK-01", "Whole Milk 1 Gallon", "4.29", "DAIRY", "GROCERY", "3.9", "Aisle 1, Bay 4", ("milk", "gallon")),
        p("BREAD-01", "Sourdough Bread Loaf", "5.49", "BAKERY", "GROCERY", "0.8", "Aisle 2, Bay 1", ("bread", "loaf")),
        p("EGGS-12", "Free Range Eggs 12 Pack", "6.99", "DAIRY", "GROCERY", "0.7", "Aisle 1, Bay 2", ("eggs", "egg")),
        p("APPLE-01", "Gala Apple", "0.89", "PRODUCE", "GROCERY", "0.2", "Aisle 5, Bay 1", ("apple", "apples"), False),
        p("BANANA-01", "Banana Bunch", "1.99", "PRODUCE", "GROCERY", "1.0", "Aisle 5, Bay 2", ("banana", "bananas"), False),
        p("CHIPS-BBQ", "Spicy BBQ Potato Chips", "3.79", "SNACKS", "STANDARD", "0.3", "Aisle 7, Bay 3", ("chips", "crisps", "spicy")),
        p("COFFEE-01", "Ground Coffee 500g", "11.49", "PANTRY", "GROCERY", "0.5", "Aisle 4, Bay 5", ("coffee",)),
        p("SOAP-01", "Hand Soap 250ml", "3.25", "HOUSEHOLD", "STANDARD", "0.3", "Aisle 9, Bay 1", ("soap", "handwash")),
        p("BATT-AA", "AA Batteries 8 Pack", "9.99", "HOUSEHOLD", "STANDARD", "0.2", "Aisle 9, Bay 6", ("batteries", "battery", "aa")),
        p("TV-55", "55 Inch 4K Television", "429.00", "ELECTRONICS", "STANDARD", "15.0", "Aisle 12, Bay 1", ("tv", "television")),
    ]


def default_customers() -> dict[str, CustomerProfile]:
    return {
        # Within the 15 km delivery radius of the store at (40.7128, -74.0060).
        "C001": CustomerProfile("C001", "Asha", "GOLD", 40.7306, -73.9866, "tok_visa_4242", "NY"),
        "C002": CustomerProfile("C002", "Ben", "BRONZE", 40.7580, -73.9855, "tok_mc_5555", "NY"),
        # About 35 km away: outside the radius.
        "C003": CustomerProfile("C003", "Chen", "SILVER", 41.0330, -73.7629, "tok_visa_1111", "NY"),
        # Card that the simulated payment provider declines.
        "C004": CustomerProfile("C004", "Dana", "BRONZE", 40.7200, -74.0000, "tok_decline", "NY"),
    }

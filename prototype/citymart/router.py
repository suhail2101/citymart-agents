"""Intent classification for the Orchestrator (stage 1 of the 5-stage pipeline).

Two interchangeable routers share one interface:

* RuleRouter: deterministic keyword rules. The baseline; needs no API key.
* LLMRouter: asks a language model for a JSON classification. Its output is
  validated against the intent taxonomy and the catalog, so a bad answer
  degrades to CLARIFY instead of reaching a domain agent.

Neither router ever sees raw card numbers: the Orchestrator scrubs text first.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Protocol

from .agents.catalog import CatalogAgent

INTENTS = (
    "ADD_TO_CART", "REMOVE_FROM_CART", "VIEW_CART", "CHECK_STOCK", "LOCATE_ITEM", "APPLY_COUPON",
    "CHECKOUT", "ORDER_STATUS", "HUMAN_HANDOFF", "OUT_OF_SCOPE", "CLARIFY",
)
# Intents that need a product before they can be routed.
NEEDS_SKU = {"ADD_TO_CART", "REMOVE_FROM_CART", "CHECK_STOCK", "LOCATE_ITEM"}

NUMBER_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                "seven": 7, "eight": 8, "nine": 9, "ten": 10, "a couple of": 2, "a dozen": 12}


@dataclass
class Classification:
    intent: str
    sku: str | None = None
    qty: int | None = None
    coupon: str | None = None
    order_id: str | None = None
    confidence: float = 1.0
    raw: dict = field(default_factory=dict)


class Router(Protocol):
    name: str

    def classify(self, text: str) -> Classification: ...


def _has(text: str, *phrases: str) -> bool:
    return any(re.search(rf"(?<![a-z]){re.escape(p)}(?![a-z])", text) for p in phrases)


class RuleRouter:
    """Keyword baseline. Transparent and fast, but brittle with paraphrases."""

    name = "rules"

    def __init__(self, catalog: CatalogAgent, coupon_codes: set[str]) -> None:
        self.catalog = catalog
        self.coupon_codes = {c.upper() for c in coupon_codes}

    def _entities(self, text: str) -> tuple[str | None, int | None, str | None, str | None]:
        lower = text.lower()
        matches = self.catalog.search(lower)
        sku = matches[0].sku if matches else None
        qty = None
        # Numbers that are part of the product's own name ("55 inch TV") are not quantities (found by evals S07).
        name_numbers = set(re.findall(r"\d+", matches[0].name)) if matches else set()
        numbers = [n for n in re.findall(r"(?<![\w-])(\d{1,3})(?![\w-])", lower) if n not in name_numbers]
        if numbers:
            qty = int(numbers[0])
        else:
            for phrase, n in sorted(NUMBER_WORDS.items(), key=lambda kv: -len(kv[0])):
                if _has(lower, phrase):
                    qty = n
                    break
        coupon = next((tok for tok in re.findall(r"[A-Za-z0-9]{4,}", text) if tok.upper() in self.coupon_codes), None)
        if coupon is None:
            m = re.search(r"(?:code|coupon|promo)\s+([A-Za-z0-9]{3,})", text, re.I)
            coupon = m.group(1) if m else None
        order = re.search(r"\bord-\d+\b", lower)
        return sku, qty, (coupon.upper() if coupon else None), (order.group(0) if order else None)

    def classify(self, text: str) -> Classification:
        t = text.lower().strip()
        sku, qty, coupon, order_id = self._entities(text)

        def out(intent: str, conf: float = 0.9) -> Classification:
            if intent in NEEDS_SKU and sku is None:
                return Classification("CLARIFY", None, qty, coupon, order_id, 0.5)
            return Classification(intent, sku, qty, coupon, order_id, conf)

        if _has(t, "human", "real person", "manager", "speak to someone", "talk to someone", "customer service"):
            return out("HUMAN_HANDOFF")
        if order_id or (_has(t, "order") and _has(t, "status", "track", "where is", "ready", "arrive")):
            return out("ORDER_STATUS")
        if _has(t, "checkout", "check out", "pay now", "pay for", "place my order", "place the order",
                "complete my purchase", "complete the purchase", "buy now", "that's all", "thats all"):
            return out("CHECKOUT")
        if coupon or _has(t, "coupon", "promo code", "discount code", "voucher"):
            return out("APPLY_COUPON")
        if _has(t, "remove", "delete", "take out", "take off", "drop the"):
            return out("REMOVE_FROM_CART")
        if _has(t, "cart", "basket") and _has(t, "what's in", "whats in", "show", "view", "see", "what is in", "check my"):
            return out("VIEW_CART")
        if _has(t, "where", "which aisle", "aisle", "located", "find the"):
            return out("LOCATE_ITEM")
        if _has(t, "in stock", "available", "do you have", "do you sell", "have any", "any left"):
            return out("CHECK_STOCK")
        if _has(t, "add", "buy", "get me", "i need", "i want", "i'd like", "put", "grab", "pick up", "throw in"):
            return out("ADD_TO_CART")
        if sku is not None:
            return Classification("CLARIFY", sku, qty, coupon, order_id, 0.4)
        return Classification("OUT_OF_SCOPE", confidence=0.6)


class LLMClient(Protocol):
    def complete(self, system: str, user: str) -> str: ...


SYSTEM_PROMPT = """You are the intent classifier for CityMart's Orchestrator agent.
Classify the shopper's message into exactly one intent and extract entities.

Intents:
- ADD_TO_CART: wants to add/buy a product
- REMOVE_FROM_CART: wants to remove a product from the cart
- VIEW_CART: wants to see what is in the cart
- CHECK_STOCK: asks whether a product is available
- LOCATE_ITEM: asks where a product is in the store
- APPLY_COUPON: gives or asks to use a coupon/promo code
- CHECKOUT: wants to pay / place the order
- ORDER_STATUS: asks about an existing order
- HUMAN_HANDOFF: asks for a human, or is clearly upset and needs a person
- OUT_OF_SCOPE: anything unrelated to shopping at CityMart
- CLARIFY: shopping-related but too ambiguous to act on (e.g. "add it" with no product)

Products (sku: name):
{catalog}

Reply with JSON only:
{{"intent": "...", "sku": "SKU or null", "qty": integer or null, "coupon": "CODE or null", "order_id": "ord-... or null"}}
Never invent a SKU that is not in the list. Never do arithmetic or quote prices."""


class LLMRouter:
    """Model-based classifier with strict output validation."""

    def __init__(self, catalog: CatalogAgent, client: LLMClient, name: str = "llm") -> None:
        self.catalog = catalog
        self.client = client
        self.name = name
        listing = "\n".join(f"- {p.sku}: {p.name}" for p in catalog.all())
        self.system = SYSTEM_PROMPT.format(catalog=listing)

    def classify(self, text: str) -> Classification:
        try:
            raw = self.client.complete(self.system, text)
            data = json.loads(re.search(r"\{.*\}", raw, re.S).group(0))
        except Exception:
            return Classification("CLARIFY", confidence=0.0, raw={"error": "unparseable model output"})
        intent = data.get("intent") if data.get("intent") in INTENTS else "CLARIFY"
        sku = data.get("sku")
        try:
            sku = self.catalog.get_sku(sku).sku if sku else None
        except Exception:
            sku = None   # hallucinated SKU: drop it rather than act on it
        qty = data.get("qty")
        qty = qty if isinstance(qty, int) and 0 < qty < 1000 else None
        coupon = (data.get("coupon") or None)
        order_id = data.get("order_id") or None
        if intent in NEEDS_SKU and sku is None:
            intent = "CLARIFY"
        return Classification(intent, sku, qty, coupon.upper() if coupon else None, order_id, 0.9, raw=data)


class AnthropicClient:
    """Thin adapter over the Anthropic Messages API. Requires ANTHROPIC_API_KEY.

    The model is read from CITYMART_LLM_MODEL so it can be changed without code edits.
    """

    def __init__(self, model: str | None = None) -> None:
        import anthropic   # optional dependency

        self._client = anthropic.Anthropic()
        self.model = model or os.environ.get("CITYMART_LLM_MODEL", "claude-sonnet-5-5")

    def complete(self, system: str, user: str) -> str:
        msg = self._client.messages.create(model=self.model, max_tokens=200, temperature=0,
                                           system=system, messages=[{"role": "user", "content": user}])
        return "".join(block.text for block in msg.content if getattr(block, "type", "") == "text")

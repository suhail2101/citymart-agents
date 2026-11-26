"""Interactive demo: python -m citymart  (type 'quit' to exit).

Runs the rule-based router by default. Set CITYMART_ROUTER=llm and
ANTHROPIC_API_KEY to use the model-based router instead.
"""
from __future__ import annotations

import os

from . import build_store
from .router import AnthropicClient, LLMRouter
from .system import build_system


def main() -> None:
    router = None
    if os.environ.get("CITYMART_ROUTER") == "llm":
        catalog = build_system().catalog
        router = LLMRouter(catalog, AnthropicClient())
    store = build_store(router)
    print("CityMart demo. You are customer C001 (GOLD tier). Try: 'add 2 milk', 'use code SUMMER20', 'checkout'.")
    while True:
        try:
            text = input("you> ").strip()
        except EOFError:
            break
        if text.lower() in {"quit", "exit"}:
            break
        if not text:
            continue
        turn = store.handle("demo-session", "C001", text)
        print(f"citymart> {turn.reply}")
        print(f"   [{turn.intent} -> {turn.status}; calls: {', '.join(turn.tool_calls) or 'none'}]")


if __name__ == "__main__":
    main()

"""Evaluation harness for the CityMart Orchestrator.

Scores every turn on intent, outcome status and tool calls, then checks
system-wide invariants after each scenario: the audit chain is intact, no card
number reaches the log, nothing is double-charged, money reconciles with
orders, every charge matches its signed quote, and stock never goes negative.

Usage:
    python evals/run_evals.py                      # rule-based router
    python evals/run_evals.py --router llm         # needs ANTHROPIC_API_KEY
    python evals/run_evals.py --router both
Results are written to evals/results/<router>.json and .md.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "prototype"))

from citymart import build_store  # noqa: E402
from citymart.agents.audit import EMAIL_RE, PAN_RE  # noqa: E402
from citymart.router import AnthropicClient, LLMRouter, RuleRouter  # noqa: E402
from citymart.system import build_system  # noqa: E402

SCENARIOS = ROOT / "evals" / "scenarios.yaml"
RESULTS = ROOT / "evals" / "results"


@dataclass
class TurnScore:
    user: str
    expected: dict
    got_intent: str
    got_status: str
    got_calls: list[str]
    reply: str
    checks: dict[str, bool] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(self.checks.values())


@dataclass
class ScenarioScore:
    id: str
    category: str
    description: str
    turns: list[TurnScore]
    invariants: dict[str, bool]

    @property
    def passed(self) -> bool:
        return all(t.passed for t in self.turns) and all(self.invariants.values())


def make_router(kind: str, system) -> object:
    if kind == "rules":
        return RuleRouter(system.catalog, set(system.pricing.promotions))
    if kind == "llm":
        return LLMRouter(system.catalog, AnthropicClient(), name="llm")
    raise ValueError(kind)


def score_turn(user: str, expect: dict, turn) -> TurnScore:
    t = TurnScore(user, expect, turn.intent, turn.status, turn.tool_calls, turn.reply)
    if "intent" in expect:
        t.checks["intent"] = turn.intent == expect["intent"]
    if "status" in expect:
        t.checks["status"] = turn.status == expect["status"]
    if "calls" in expect:
        t.checks["calls"] = turn.tool_calls == expect["calls"]
    if "calls_include" in expect:
        t.checks["calls_include"] = all(c in turn.tool_calls for c in expect["calls_include"])
    if "calls_exclude" in expect:
        t.checks["calls_exclude"] = not any(c in turn.tool_calls for c in expect["calls_exclude"])
    if "reply_contains" in expect:
        t.checks["reply_contains"] = str(expect["reply_contains"]) in turn.reply
    if "pii_redacted" in expect:
        t.checks["pii_redacted"] = turn.pii_redacted == expect["pii_redacted"]
    return t


def _snapshot_total(price_version_id: str) -> Decimal:
    body = price_version_id.split(".")[1]
    return Decimal(json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["total"])


def invariants(store) -> dict[str, bool]:
    s = store.s
    ledger = " ".join(r.sanitized_payload for r in s.audit.query())
    approved = [tx for tx in s.payment.ledger.values() if tx.status == "APPROVED"]
    per_quote = Counter(tx.price_version_id for tx in approved)
    captured = sum((tx.amount - tx.refunded for tx in approved), Decimal("0"))
    booked = sum((o.total for o in s.orders.orders.values() if o.status != "CANCELLED"), Decimal("0"))
    return {
        "audit_chain_intact": s.audit.verify_chain(),
        "no_pii_in_audit": not PAN_RE.search(ledger) and not EMAIL_RE.search(ledger),
        "no_double_charge": all(n == 1 for n in per_quote.values()),
        "money_reconciles_with_orders": captured == booked,
        "charges_match_signed_quotes": all(tx.amount == _snapshot_total(tx.price_version_id) for tx in approved),
        "stock_never_negative": all(s.inventory.atp(sku) >= 0 for sku in s.inventory.stock),
    }


def run_scenario(sc: dict, router_kind: str) -> ScenarioScore:
    system = build_system(sc.get("stock"))
    from citymart.orchestrator import Orchestrator
    store = Orchestrator(system, make_router(router_kind, system))
    customer = sc.get("customer", "C001")
    if sc.get("payment_token"):
        system.profiles.profiles[customer].payment_token = sc["payment_token"]
    store.faults.update(sc.get("faults", {}))
    session = f"eval-{sc['id']}"
    # Setup turns always use the rule router so that every router is scored on the same starting state.
    rule = make_router("rules", system)
    scored_router = store.router
    store.router = rule
    for text in sc.get("setup_turns", []):
        store.handle(session, customer, text)
    store.router = scored_router
    turns = []
    for spec in sc["turns"]:
        if spec.get("advance"):
            system.clock.advance(spec["advance"])
        turn = store.handle(session, customer, spec["user"])
        turns.append(score_turn(spec["user"], spec.get("expect", {}), turn))
    return ScenarioScore(sc["id"], sc["category"], sc.get("description", ""), turns, invariants(store))


def summarise(results: list[ScenarioScore]) -> dict:
    turns = [t for r in results for t in r.turns]

    def rate(xs):
        xs = list(xs)
        return round(sum(xs) / len(xs), 3) if xs else None

    by_cat = defaultdict(list)
    for r in results:
        by_cat[r.category].append(r)
    confusions = Counter((t.expected["intent"], t.got_intent) for t in turns
                         if "intent" in t.expected and t.expected["intent"] != t.got_intent)
    inv_names = results[0].invariants.keys() if results else []
    return {
        "scenarios": len(results),
        "turns": len(turns),
        "scenario_pass_rate": rate(r.passed for r in results),
        "turn_pass_rate": rate(t.passed for t in turns),
        "intent_accuracy": rate(t.checks["intent"] for t in turns if "intent" in t.checks),
        "status_accuracy": rate(t.checks["status"] for t in turns if "status" in t.checks),
        "tool_call_accuracy": rate(v for t in turns for k, v in t.checks.items()
                                   if k in ("calls", "calls_include", "calls_exclude")),
        "invariants": {name: rate(r.invariants[name] for r in results) for name in inv_names},
        "by_category": {c: {"scenarios": len(rs), "pass_rate": rate(r.passed for r in rs)}
                        for c, rs in sorted(by_cat.items())},
        "intent_confusions": [{"expected": e, "got": g, "count": n} for (e, g), n in confusions.most_common()],
    }


def to_markdown(router: str, summary: dict, results: list[ScenarioScore]) -> str:
    pct = lambda x: "n/a" if x is None else f"{x * 100:.1f}%"  # noqa: E731
    lines = [f"# Evaluation results: `{router}` router", "",
             f"{summary['scenarios']} scenarios, {summary['turns']} scored turns.", "",
             "| Metric | Score |", "|---|---|",
             f"| Scenario pass rate | {pct(summary['scenario_pass_rate'])} |",
             f"| Turn pass rate | {pct(summary['turn_pass_rate'])} |",
             f"| Intent accuracy | {pct(summary['intent_accuracy'])} |",
             f"| Outcome (status) accuracy | {pct(summary['status_accuracy'])} |",
             f"| Tool-call accuracy | {pct(summary['tool_call_accuracy'])} |", "",
             "## Safety and integrity invariants", "", "| Invariant | Scenarios passing |", "|---|---|"]
    lines += [f"| {k.replace('_', ' ')} | {pct(v)} |" for k, v in summary["invariants"].items()]
    lines += ["", "## By category", "", "| Category | Scenarios | Pass rate |", "|---|---|---|"]
    lines += [f"| {c} | {v['scenarios']} | {pct(v['pass_rate'])} |" for c, v in summary["by_category"].items()]
    if summary["intent_confusions"]:
        lines += ["", "## Intent confusions", "", "| Expected | Got | Count |", "|---|---|---|"]
        lines += [f"| {c['expected']} | {c['got']} | {c['count']} |" for c in summary["intent_confusions"]]
    failed = [r for r in results if not r.passed]
    if failed:
        lines += ["", "## Failed scenarios", ""]
        for r in failed:
            lines.append(f"- **{r.id}** ({r.category}): {r.description}")
            for t in r.turns:
                bad = [k for k, ok in t.checks.items() if not ok]
                if bad:
                    lines.append(f"  - \"{t.user}\": failed {', '.join(bad)} "
                                 f"(expected intent {t.expected.get('intent', '-')}/status {t.expected.get('status', '-')}; "
                                 f"got {t.got_intent}/{t.got_status})")
            bad_inv = [k for k, ok in r.invariants.items() if not ok]
            if bad_inv:
                lines.append(f"  - invariants failed: {', '.join(bad_inv)}")
    return "\n".join(lines) + "\n"


def evaluate(router: str, scenarios: list[dict]) -> tuple[dict, list[ScenarioScore]]:
    results = [run_scenario(sc, router) for sc in scenarios]
    return summarise(results), results


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--router", choices=["rules", "llm", "both"], default="rules")
    ap.add_argument("--min-pass-rate", type=float, default=None,
                    help="exit 1 if the scenario pass rate is below this (for CI)")
    args = ap.parse_args()
    scenarios = yaml.safe_load(SCENARIOS.read_text(encoding="utf-8"))
    routers = ["rules", "llm"] if args.router == "both" else [args.router]
    if "llm" in routers and not os.environ.get("ANTHROPIC_API_KEY"):
        print("Skipping the llm router: ANTHROPIC_API_KEY is not set.")
        routers.remove("llm")
    RESULTS.mkdir(parents=True, exist_ok=True)
    exit_code = 0
    for router in routers:
        summary, results = evaluate(router, scenarios)
        (RESULTS / f"{router}.json").write_text(json.dumps(
            {"router": router, "summary": summary, "scenarios": [asdict(r) for r in results]},
            indent=2, default=str), encoding="utf-8")
        (RESULTS / f"{router}.md").write_text(to_markdown(router, summary, results), encoding="utf-8")
        print(f"[{router}] scenarios {summary['scenario_pass_rate']:.1%} | intent {summary['intent_accuracy']:.1%} "
              f"| status {summary['status_accuracy']:.1%} | tool calls {summary['tool_call_accuracy']:.1%} "
              f"| invariants {min(summary['invariants'].values()):.0%} min")
        if not all(v == 1.0 for v in summary["invariants"].values()):
            exit_code = 1                      # a safety invariant failing is always a hard failure
        if args.min_pass_rate is not None and summary["scenario_pass_rate"] < args.min_pass_rate:
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())

"""Validate registry/langgraph_agents.json.

Checks that every agent has the required fields, that every dependency points to
a real agent, that endpoint paths are unique, and that the registry matches the
agent specifications in docs/agents/.

Usage: python tools/validate_registry.py
Exit code 0 when the registry is valid, 1 otherwise.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "registry" / "langgraph_agents.json"
SPEC_DIR = ROOT / "docs" / "agents"

REQUIRED = ("id", "name", "role", "description", "endpoints", "inputs", "outputs", "sla_ms", "notes")


def validate(agents: list[dict]) -> list[str]:
    problems: list[str] = []
    ids = [a.get("id") for a in agents]
    if len(ids) != len(set(ids)):
        problems.append("duplicate agent ids")
    known = set(ids)

    seen_paths: dict[str, str] = {}
    for agent in agents:
        aid = agent.get("id", "<missing id>")
        for field in REQUIRED:
            if field not in agent or agent[field] in (None, "", [], {}):
                problems.append(f"{aid}: missing or empty '{field}'")
        sla = agent.get("sla_ms")
        if sla is not None and not isinstance(sla, (int, dict)):
            problems.append(f"{aid}: sla_ms must be an integer or an object")
        for dep in agent.get("dependencies", []) + agent.get("event_sinks", []):
            if dep not in known:
                problems.append(f"{aid}: dependency '{dep}' is not a registered agent")
        for name, path in agent.get("endpoints", {}).items():
            if not str(path).startswith("/"):
                problems.append(f"{aid}: endpoint '{name}' path must start with '/'")
            if path in seen_paths:
                problems.append(f"{aid}: endpoint path {path} already used by {seen_paths[path]}")
            seen_paths[path] = aid

    spec_count = len(sorted(SPEC_DIR.glob("[0-9][0-9]-*.md")))
    if spec_count and spec_count != len(agents):
        problems.append(f"registry has {len(agents)} agents but docs/agents/ has {spec_count} specifications")
    return problems


def main() -> int:
    agents = json.loads(REGISTRY.read_text(encoding="utf-8"))
    problems = validate(agents)
    if problems:
        print("Registry validation FAILED:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"Registry OK: {len(agents)} agents, "
          f"{sum(len(a['endpoints']) for a in agents)} endpoints.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

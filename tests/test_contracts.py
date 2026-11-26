"""The registry and OpenAPI contract stay valid and in sync."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(*args):
    return subprocess.run([sys.executable, *args], cwd=ROOT, capture_output=True, text=True)


def test_registry_is_valid():
    r = run("tools/validate_registry.py")
    assert r.returncode == 0, r.stdout


def test_openapi_matches_registry():
    r = run("tools/generate_openapi.py", "--check")
    assert r.returncode == 0, r.stdout


def test_implemented_tool_calls_exist_in_registry():
    """Every agent the prototype calls is a registered agent."""
    agents = {a["id"] for a in json.loads((ROOT / "registry/langgraph_agents.json").read_text())}
    from citymart import build_store
    store = build_store()
    for t in ["add 2 milk", "is bread in stock", "where are the eggs", "use code SUMMER20", "checkout",
              "where is my order", "I want to talk to a manager"]:
        store.handle("s", "C001", t)
    called = {c.split(".")[0] for calls in store.calls.values() for c in calls}
    assert called <= agents, called - agents

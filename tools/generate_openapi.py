"""Generate api/openapi.yaml from registry/langgraph_agents.json.

Every registry endpoint becomes a POST operation. Request and response bodies
are built from the agent's declared inputs and outputs, every operation shares
the system-wide error schema, and the agent's SLA is recorded as an extension.
Field types come from FIELD_TYPES below; unknown fields default to string.

Usage: python tools/generate_openapi.py   (rewrites api/openapi.yaml)
       python tools/generate_openapi.py --check   (exit 1 if the file is stale)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "registry" / "langgraph_agents.json"
OUT = ROOT / "api" / "openapi.yaml"

MONEY = {"type": "string", "pattern": r"^-?\d+\.\d{2}$", "description": "Decimal money, 2 places. Never a float."}
FIELD_TYPES: dict[str, dict] = {
    "qty": {"type": "integer", "minimum": 1},
    "limit": {"type": "integer", "minimum": 1},
    "amount": MONEY, "cart_total": MONEY, "cart_total_value": MONEY, "delivery_fee": MONEY,
    "fee": MONEY, "estimated_refund": MONEY,
    "available_qty": {"type": "integer"}, "eta_minutes": {"type": "integer"},
    "distance_km": {"type": "number"}, "total_distance_meters": {"type": "number"},
    "estimated_time_seconds": {"type": "integer"}, "sequence_id": {"type": "integer"},
    "serviceable": {"type": "boolean"}, "is_returnable": {"type": "boolean"},
    "requires_approval": {"type": "boolean"}, "accessibility_flag": {"type": "boolean"},
    "expires_at": {"type": "string", "format": "date-time"},
    "timestamp": {"type": "string", "format": "date-time"},
    "generated_at": {"type": "string", "format": "date-time"},
    "eta": {"type": "string", "format": "date-time"},
    "idempotency_key": {"type": "string", "format": "uuid", "description": "Required on every state-changing call."},
    "trace_id": {"type": "string"},
    "cart_items": {"type": "array", "items": {"$ref": "#/components/schemas/LineItem"}},
    "reservation_ids": {"type": "array", "items": {"type": "string"}},
    "target_skus": {"type": "array", "items": {"type": "string"}},
    "applied_coupons": {"type": "array", "items": {"type": "string"}},
    "daily_sales_90d": {"type": "array", "items": {"type": "integer"}},
    "breakdown": {"type": "object", "additionalProperties": True},
    "attributes": {"type": "object", "additionalProperties": True},
}
# Inputs that are optional even though the registry lists them.
OPTIONAL = {"manager_override_token(optional)", "user_constraints", "limit", "current_location",
            "accessibility_flag", "agent_alerts", "management_commands", "upcoming_events"}


def field_schema(name: str) -> dict:
    return dict(FIELD_TYPES.get(name, {"type": "string"}))


def clean(name: str) -> str:
    return name.replace("(optional)", "")


def build(agents: list[dict]) -> dict:
    paths: dict[str, dict] = {}
    tags = []
    for agent in agents:
        aid = agent["id"]
        tags.append({"name": aid, "description": f"{agent['name']}: {agent['role']}"})
        writes = "idempotency_key" in agent.get("inputs", [])
        for op_name, path in agent["endpoints"].items():
            req_props = {clean(f): field_schema(clean(f)) for f in agent.get("inputs", [])}
            required = [clean(f) for f in agent.get("inputs", []) if f not in OPTIONAL]
            resp_props = {f: field_schema(f) for f in agent.get("outputs", [])}
            op = {
                "tags": [aid],
                "operationId": f"{aid}__{op_name}",
                "summary": f"{agent['name']}: {op_name.replace('_', ' ')}",
                "description": agent.get("notes", ""),
                "requestBody": {"required": True, "content": {"application/json": {"schema": {
                    "type": "object", "properties": req_props, "required": required}}}},
                "responses": {
                    "200": {"description": "Success", "content": {"application/json": {"schema": {
                        "type": "object", "properties": resp_props}}}},
                    "default": {"description": "Error (shared schema)", "content": {"application/json": {
                        "schema": {"$ref": "#/components/schemas/Error"}}}},
                },
                "x-agent": aid,
                "x-sla-ms": agent.get("sla_ms"),
            }
            if agent.get("error_codes"):
                op["x-error-codes"] = agent["error_codes"]
            if writes:
                op["x-idempotent"] = True
            paths[path] = {"post": op}
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "CityMart Agent Interfaces",
            "version": "0.2.0",
            "description": ("Generated from registry/langgraph_agents.json by tools/generate_openapi.py. "
                            "Do not edit by hand. All calls are brokered by the Orchestrator; "
                            "agents never call each other directly."),
        },
        "tags": tags,
        "paths": paths,
        "components": {"schemas": {
            "Error": {
                "type": "object",
                "required": ["status", "error_code", "machine_message", "human_message", "trace_id", "retryable"],
                "properties": {
                    "status": {"type": "string", "enum": ["ERROR"]},
                    "error_code": {"type": "string", "example": "INSUFFICIENT_STOCK"},
                    "machine_message": {"type": "string"},
                    "human_message": {"type": "string"},
                    "trace_id": {"type": "string"},
                    "retryable": {"type": "boolean"},
                },
            },
            "LineItem": {
                "type": "object", "required": ["sku", "qty"],
                "properties": {"sku": {"type": "string"}, "qty": {"type": "integer", "minimum": 1}},
            },
        }},
    }


def render(agents: list[dict]) -> str:
    return yaml.safe_dump(build(agents), sort_keys=False, allow_unicode=True, width=110)


def main() -> int:
    agents = json.loads(REGISTRY.read_text(encoding="utf-8"))
    text = render(agents)
    if "--check" in sys.argv:
        if OUT.read_text(encoding="utf-8") != text:
            print("api/openapi.yaml is out of date. Run: python tools/generate_openapi.py")
            return 1
        print("api/openapi.yaml is up to date.")
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"Wrote {OUT.relative_to(ROOT)}: {len(build(agents)['paths'])} operations.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

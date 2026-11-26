# Decision Register

Where the registry and the agent specifications disagreed, the specification in `docs/agents/` wins. Each change below was made in `registry/langgraph_agents.json`.

| # | Item | Registry before | Specification | Decision |
|---|------|-----------------|---------------|----------|
| D1 | Orchestrator dependency `staff_agent` | Pointed to a non-existent agent | Agent is `staff_hr_agent` | Renamed; Orchestrator now lists all 14 routed spokes, with Audit and Analytics as event sinks |
| D2 | Free-delivery threshold | $50 | Cart value above $100 (10-delivery-agent.md) | $100 |
| D3 | Procurement auto-approval limit | $1,000 | $5,000 (13-procurement-agent.md, README) | $5,000 |
| D4 | Catalog latency target | 200 ms | Under 150 ms (03-catalog-agent.md) | 150 ms |
| D5 | Payment `charge` inputs | No `price_version_id` | Payment verifies the signed Pricing snapshot (README, onboarding rule 3) | Added `price_version_id` |
| D6 | Inventory `validate_reservations` | Mentioned in notes, no endpoint | Onboarding rule 2 calls it before pricing | Added `/inv/validate` |
| D7 | Missing inputs, outputs and SLAs (Catalog, Order, Staff & HR, Procurement, Forecasting, Audit) | Absent | Taken from each agent's input/output section | Filled in; batch and background agents use `{"mode": ...}` |

## Open item

| Item | Conflict | Current choice |
|------|----------|----------------|
| Payment idempotency retention | 08-payment-agent.md says 24 hours; README and registry say 30 days | 30 days (the safer, longer window) |

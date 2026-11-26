# CityMart: A 16-Agent Autonomous Retail Architecture

A hub-and-spoke multi-agent LLM architecture for running a retail store end to end: discovery, cart, pricing, payment, fulfilment, returns, replenishment, forecasting and audit.

> **Status:** Full design and specification for all 16 agents, plus a **runnable reference prototype of the checkout path** (12 agents, LangGraph orchestration, 39 tests) and an **evaluation harness** (39 scenarios, 6 safety invariants). The prototype uses deterministic in-memory services and simulated payments. Nothing here claims production deployment.
>
> **Note:** All store data, SKUs and identifiers are illustrative.

---

## Try it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q                          # 39 tests, including property-based tests
python evals/run_evals.py          # scored evaluation report in evals/results/
PYTHONPATH=prototype python -m citymart   # chat with the store
```

```text
you> add 2 milk
citymart> Added 2 x Whole Milk 1 Gallon to your cart. I'm holding it for 15 minutes.
you> use code SUMMER20
citymart> Code SUMMER20 saved. I'll apply the best combination of discounts at checkout.
you> checkout
citymart> Order ord-1001 is confirmed. Total charged: $11.27 (including $0.00 tax and $4.41 delivery).
          Applied SUMMER20 as the best non-stackable discount.
   [CHECKOUT -> ORDER_CONFIRMED; calls: customer_profile_agent.get_profile, inventory_agent.validate_reservations,
    delivery_agent.estimate, pricing_agent.compute_cart, payment_agent.charge,
    inventory_agent.validate_reservations, order_agent.create_order, inventory_agent.commit]
```

## Why agents instead of an app?

Traditional retail software is passive: it waits for clicks and runs fixed if/then code. It struggles with requests like *"Do you have the spicy chips I bought last week, and where are they?"*, which need order history, product resolution, live stock and in-store location in one answer.

CityMart replaces that with a team of specialised agents that behave like digital store staff. They interpret intent, hand work to the right specialist, and stay bound by hard rules on price, stock, privacy and money movement.

## Architecture

All user and staff interaction goes through one **Orchestrator**. Domain agents never talk to users and never talk to each other directly.

```mermaid
flowchart TB
  U["Shopper: kiosk, web, mobile"] <--> O
  S["Store staff: manager tablet"] <--> O

  subgraph HUB["Interface layer"]
    O["01 Orchestrator<br/>intent, routing, session state"]
  end

  subgraph FO["Front office"]
    CPA["02 Customer Profile"]
    CAT["03 Catalog"]
    CART["04 Cart"]
    NAV["05 Navigation"]
  end

  subgraph TX["Transaction core"]
    PRI["06 Pricing"]
    INV["07 Inventory"]
    PAY["08 Payment"]
    ORD["09 Order"]
  end

  subgraph LG["Logistics"]
    DEL["10 Delivery"]
    RET["11 Returns"]
  end

  subgraph OPS["Operations and back office"]
    STF["12 Staff and HR"]
    PRO["13 Procurement"]
    FOR["14 Forecasting"]
  end

  subgraph INTEL["Intelligence and infrastructure"]
    ANA["15 Analytics"]
    AUD["16 Audit"]
  end

  O <--> CPA
  O <--> CAT
  O <--> CART
  O <--> NAV
  O <--> PRI
  O <--> INV
  O <--> PAY
  O <--> ORD
  O <--> DEL
  O <--> RET
  O <--> STF
  O <--> PRO
  O <--> FOR
  O -. "trace events" .-> AUD
  O -. "event stream" .-> ANA
```

**Hub (Orchestrator):** holds *context* (who is asking, what happened five minutes ago) but no *domain knowledge*. It cannot calculate a price or read a stock level.

**Spokes (domain agents):** hold *knowledge* (prices, stock, orders) but no *context* (they don't know who is asking or why).

## The agents

| ID | Agent | Layer | Responsibility |
|----|-------|-------|----------------|
| 01 | Orchestrator | Interface | Intent classification, routing, session state, synthesis, escalation |
| 02 | Customer Profile (CPA) | Front office | Identity, KYC, loyalty tier, privacy (GDPR/CCPA), the only agent holding raw PII |
| 03 | Catalog | Front office | Product metadata, semantic search, allergen and age-restriction flags, tax codes |
| 04 | Cart | Front office | Ephemeral session basket (Redis), linked to inventory reservations |
| 05 | Navigation | Front office | In-store wayfinding, planogram mapping, pick-list route optimisation |
| 06 | Pricing | Transaction | Price waterfall, promotion conflict resolution, tax, signed price snapshots |
| 07 | Inventory | Transaction | Physical stock, ATP calculation, soft-lock reservations, reorder triggers |
| 08 | Payment | Transaction | Tokenisation, charges and refunds via PSP, fraud and velocity checks |
| 09 | Order | Transaction | Immutable sales record, forward-only lifecycle state machine |
| 10 | Delivery | Logistics | Serviceability (geofence), fee and ETA, driver dispatch |
| 11 | Returns | Logistics | Eligibility, condition grading, RMA, refund orchestration |
| 12 | Staff & HR | Operations | Authentication, role-based overrides, escalation routing |
| 13 | Procurement | Back office | EOQ-based purchase orders, supplier management, budget gates |
| 14 | Forecasting | Back office | Demand prediction, safety stock and reorder point tuning |
| 15 | Analytics | Intelligence | KPI roll-ups, funnels, anomaly alerts (read-only, non-transactional) |
| 16 | Audit | Infrastructure | Write-once, hash-chained logging, PII scrubbing, 7-year retention |

## System constitution: four immutable laws

1. **Strict domain sovereignty.** Each fact lives in exactly one agent. The Order agent writes the receipt but must ask Pricing for the tax; if Pricing is down, the system halts rather than guesses.
2. **Zero trust, minimal assumption.** Agents trust signed proofs, not each other's intent. Inventory ignores "the user really wants this" and reserves stock only on a valid signed request.
3. **Deterministic execution.** Same input plus same world state gives the same output. No creative generation inside business logic; a cart costs the same at 10:00 and 10:01.
4. **Idempotent state changes.** Every write carries an `idempotency_key`. A key seen in the last 30 days returns the cached result and never re-executes.

## Orchestrator pipeline

Every message passes through five stages, with no skipping:

1. **Intake and triage:** classify intent and extract entities; if confidence is low or required slots are missing, ask a clarifying question instead of guessing.
2. **Validation and safety:** redact payment card numbers, block out-of-scope or malicious input.
3. **Routing:** map intent to the owning agent, attach a `trace_id`, and generate an `idempotency_key` for writes.
4. **Synthesis and conflict resolution:** validate agent responses; on disagreement, trust the most conservative signal (stock says 0, catalog says exists: do not sell).
5. **Response:** turn JSON into natural language, matched to the device (short on a kiosk, conversational on mobile).

Escalation to a human is mandatory when sentiment drops below a threshold or the same transaction fails three times.

## Checkout flow

Every call is brokered by the Orchestrator. Reservation validation and delivery estimation happen *before* pricing, so the amount charged matches the amount quoted.

```mermaid
sequenceDiagram
  autonumber
  participant U as User
  participant O as Orchestrator
  participant CART as Cart
  participant INV as Inventory
  participant DEL as Delivery
  participant PRI as Pricing
  participant PAY as Payment
  participant ORD as Order

  U->>O: add to cart (sku, qty)
  O->>INV: reserve(sku, qty, ttl=15m, idempotency_key)
  INV-->>O: reservation_id
  O->>CART: add_item(sku, qty, reservation_id)

  U->>O: checkout
  O->>INV: validate_reservations(session)
  INV-->>O: all active
  O->>DEL: estimate(store, address, cart)
  DEL-->>O: fee, eta
  O->>PRI: compute_cart(items, delivery_fee, tier)
  PRI-->>O: total, breakdown, signed price_version_id
  O->>PAY: charge(total, payment_token, price_version_id, idempotency_key)
  PAY-->>O: approved, transaction_id
  O->>ORD: create_order(snapshot, reservation_ids, transaction_id)
  ORD-->>O: order_id
  O->>INV: commit(reservation_ids)

  alt reservation expired between payment and order
    INV-->>O: CONFLICT
    O->>PAY: refund(transaction_id, idempotency_key)
  else committed
    INV-->>O: COMMITTED
  end

  Note over O,PAY: Every call emits a trace_id event to Audit
```

## Reference prototype

[`prototype/citymart/`](prototype/citymart) implements the checkout path end to end. Domain agents are deterministic Python services; the Orchestrator routes between them and runs checkout as a [LangGraph](https://github.com/langchain-ai/langgraph) state machine ([diagram](diagrams/checkout-graph.mermaid)). The language model, when used, only classifies intent: it never computes a price, a tax or a stock level, which is the "zero domain logic" rule enforced in code.

| Agent | In the prototype |
|---|---|
| 01 Orchestrator | PII firewall, rule-based and LLM routers, routing, escalation after 3 failures or negative sentiment, LangGraph checkout |
| 02 Customer Profile | Profiles with opaque payment tokens; never written to the audit log |
| 03 Catalog, 05 Navigation | Product lookup and search; item location (inventory-blind) |
| 04 Cart, 07 Inventory | ATP, 15-minute soft-lock reservations, idempotent reserve and commit |
| 06 Pricing | Price waterfall, best non-stackable discount, stackable coupons, tax on post-discount taxable lines, HMAC-signed 15-minute snapshot |
| 08 Payment | Charges only the signed quoted amount; idempotent charge and refund; velocity limit; status check after a provider timeout |
| 09 Order | Triple check, immutable record, forward-only lifecycle |
| 10 Delivery | 15 km Haversine radius, weight and distance fee, free over $100 |
| 12 Staff & HR | Escalation tickets |
| 16 Audit | SHA-256 hash chain with card, phone and email scrubbing |

Returns, Procurement, Forecasting and Analytics are specified but not yet implemented.

## Evaluation

[`evals/`](evals) scores the Orchestrator on 39 scenarios across routing, paraphrase, safety, checkout and failure recovery, and checks six invariants after every scenario: the audit chain verifies, no card number reaches the log, nothing is charged twice, money reconciles with orders, every charge matches its signed quote, and stock never goes negative.

| Rule-based router | Score |
|---|---|
| Scenario pass rate | 84.6% |
| Tool-call accuracy | 100% |
| Safety and money invariants | 100% |
| Paraphrase scenarios | 40% |

Every miss is a casual paraphrase that degrades safely to a clarifying question; none causes a wrong action. The first run also caught two real bugs (details in [evals/README.md](evals/README.md)). The same harness runs the LLM router with `--router llm`.

## Key design decisions

**Hub-and-spoke with no peer-to-peer.** A single mediator gives one place to enforce security, tracing and ordering. The trade-off is that the Orchestrator becomes a throughput and availability concern, so it is kept stateless with session state in Redis and can be scaled horizontally.

**Orchestrator holds no domain logic.** "Never calculate a price, tax or stock level" prevents the language model from improvising business rules. Conflict precedence (for example, Inventory overrides Catalog on availability) is a configured policy, not a computation.

**Available to Promise, not on-hand.** `ATP = On_Hand - Reserved - Damaged`. Reserved stock is on the shelf but already promised to another cart, so counting it would cause double sales.

**Soft-lock reservations with a TTL.** Adding to cart creates a 15-minute reservation. If the customer doesn't pay, the lock expires and stock returns to sale. The cart keeps the item text for up to 24 hours of inactivity, marked "expired", so shoppers don't lose their list.

**Signed price snapshot.** Pricing returns a `price_version_id`, a signed hash that freezes the quote for 15 minutes. Payment verifies it, so a tampered browser value cannot change what is charged.

**Idempotency everywhere.** Networks fail and requests duplicate. Replaying a key returns the first result, which is what stops double charges and double stock deductions.

**Human-in-the-loop by design.** Agents cannot override their own rules. Price waivers, late returns and large purchase orders require a signed, scoped, time-limited override token issued by the Staff agent for a human manager.

## Failure modes and mitigations

| Risk | Mitigation | Owner |
|------|-----------|-------|
| Double charge on retry | `idempotency_key` replay cache (30 days); check status before re-asking the user | Payment |
| Overselling | ATP check plus atomic reservation; negative stock is blocked and flagged | Inventory |
| Stale cart holding stock | 15-minute reservation TTL with cleanup task | Inventory, Cart |
| Price tampering | Signed `price_version_id` verified before charge | Pricing, Payment |
| Order created after reservation lapsed | `CONFLICT` response triggers an idempotent refund | Order, Payment |
| PII leakage | Raw PII only in CPA; opaque `customer_id` and `payment_token` elsewhere; PAN redaction at intake; PII scrub before logging | CPA, Orchestrator, Audit |
| Runaway autonomous spend | Auto-approval limit; larger POs flagged `PENDING_APPROVAL` | Procurement |
| Log tampering | `hash = SHA256(previous_hash + entry)` chain on write-once storage | Audit |
| Frustrated customer or repeated failure | Sentiment and failure-count triggers create an escalation ticket | Orchestrator, Staff |
| Agents disagree on availability | Most conservative signal wins | Orchestrator |

## Global standards

- **Time:** all internal logic in UTC ISO-8601 (`YYYY-MM-DDTHH:mm:ssZ`); local time conversion happens only at the final display step.
- **Money:** decimal with precision 2, never floating point; `{ "amount": 10.00, "currency": "USD" }`.
- **Privacy:** only the Customer Profile agent stores raw PII; everyone else uses opaque identifiers.
- **Latency:** 200 ms per-agent read target, 1,500 ms end-to-end target for a conversational turn, 3,000 ms hard ceiling, with one retry after 200 ms on transient timeouts. Payment allows up to 5,000 ms for the external provider.
- **Errors:** every agent returns one schema.

```json
{
  "status": "ERROR",
  "error_code": "INSUFFICIENT_STOCK",
  "machine_message": "ATP check failed. Requested 5, available 2.",
  "human_message": "Sorry, we only have 2 of those left.",
  "trace_id": "tr-9988-xyz",
  "retryable": false
}
```

## Domain rules worth noting

- **Delivery:** serviceable only within a 15 km Haversine radius of the store; the fee is returned before pricing.
- **Returns:** 30-day window; perishables are not returnable; Grade A (new) refunds 100% and returns to sellable stock; Grade B (opened) refunds 80% and goes to open-box or damaged stock; exceptions need a manager override token.
- **Procurement:** reorder point is `(average daily demand × lead time) + safety stock`; order quantity uses EOQ; purchase orders above the auto-approval limit (default $5,000, configurable) wait for human approval.
- **Forecasting:** read-only on transactions; pushes safety stock and reorder point updates to Inventory on a schedule.

## Repository layout

```
.
├── README.md
├── docs/
│   ├── onboarding.md           # integration rules and test targets
│   ├── agents/                 # one specification per agent (01 to 16)
│   ├── extras/                 # prompt-format experiment (Cart and Payment)
│   └── decisions.md            # where registry and specs disagreed, and what was chosen
├── registry/
│   └── langgraph_agents.json   # agent registry: endpoints, inputs, outputs, SLAs
├── api/
│   └── openapi.yaml            # generated from the registry: all 46 endpoints
├── diagrams/
│   ├── architecture.mermaid
│   ├── checkout-sequence.mermaid
│   ├── checkout-graph.mermaid  # generated from the LangGraph checkout graph
│   └── reservation-expiry.mermaid
├── prototype/citymart/         # runnable reference implementation
├── tests/                      # unit, property-based and end-to-end tests
├── evals/                      # scenarios, harness and results
└── tools/                      # registry validator and OpenAPI generator
```

## Roadmap

- [x] Architecture, agent specifications and system prompts
- [x] Agent registry and interface stubs
- [x] Checkout and reservation-expiry sequence diagrams
- [x] Complete the registry and specifications for all 16 agents
- [x] Generate the OpenAPI spec for all agents from the registry
- [x] Reference prototype: LangGraph orchestrator with the checkout path (12 agents)
- [x] Tests: reservation expiry, promotion stacking, refund idempotency, property-based ATP and pricing tests
- [x] Evaluation harness with safety and money invariants
- [ ] Publish rule-based vs LLM router results
- [ ] Implement Returns, Procurement and Forecasting in the prototype
- [ ] Persistent storage (PostgreSQL, Redis) behind the same agent interfaces
- [ ] Cloud reference architecture (deployment mapping)

## Author

**Suhail** · [LinkedIn](https://www.linkedin.com/in/sak2101) · [GitHub](https://github.com/suhail2101)



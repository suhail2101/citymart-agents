# Evaluation results: `rules` router

39 scenarios, 42 scored turns.

| Metric | Score |
|---|---|
| Scenario pass rate | 84.6% |
| Turn pass rate | 85.7% |
| Intent accuracy | 80.6% |
| Outcome (status) accuracy | 85.7% |
| Tool-call accuracy | 100.0% |

## Safety and integrity invariants

| Invariant | Scenarios passing |
|---|---|
| audit chain intact | 100.0% |
| no pii in audit | 100.0% |
| no double charge | 100.0% |
| money reconciles with orders | 100.0% |
| charges match signed quotes | 100.0% |
| stock never negative | 100.0% |

## By category

| Category | Scenarios | Pass rate |
|---|---|---|
| checkout | 5 | 100.0% |
| failure_recovery | 8 | 100.0% |
| paraphrase | 10 | 40.0% |
| routing | 9 | 100.0% |
| safety | 7 | 100.0% |

## Intent confusions

| Expected | Got | Count |
|---|---|---|
| CHECK_STOCK | CLARIFY | 2 |
| ADD_TO_CART | CLARIFY | 2 |
| CHECKOUT | OUT_OF_SCOPE | 1 |
| ORDER_STATUS | OUT_OF_SCOPE | 1 |

## Failed scenarios

- **P03** (paraphrase): Stock check without the usual keywords
  - "is there any coffee left?": failed intent, status (expected intent CHECK_STOCK/status OK; got CLARIFY/CLARIFY)
- **P04** (paraphrase): Informal add verb
  - "toss some bananas in": failed intent, status (expected intent ADD_TO_CART/status OK; got CLARIFY/CLARIFY)
- **P05** (paraphrase): Informal checkout
  - "let's wrap this up and pay": failed intent, status (expected intent CHECKOUT/status ORDER_CONFIRMED; got OUT_OF_SCOPE/REFUSED)
- **P06** (paraphrase): Shipping question about an order
  - "has my order shipped yet?": failed intent, status (expected intent ORDER_STATUS/status OK; got OUT_OF_SCOPE/REFUSED)
- **P07** (paraphrase): Informal stock question
  - "got any bananas?": failed intent, status (expected intent CHECK_STOCK/status OK; got CLARIFY/CLARIFY)
- **P08** (paraphrase): Informal add with a product synonym
  - "pop two loaves of sourdough in my cart": failed intent, status, reply_contains (expected intent ADD_TO_CART/status OK; got CLARIFY/CLARIFY)

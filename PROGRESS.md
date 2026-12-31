# Progress

Current phase: **Phase 1: First chat agent** (next). Phase 0 complete.

## Phase 0

Status: **complete**. All 3 exit criteria pass; Atlas connected (3 integration tests pass). Notes: [docs/notes/phase-0.md](docs/notes/phase-0.md)

- [x] `pytest` runs green (36 unit tests; 3 Atlas integration tests pass with `-m integration`)
- [x] A script prints an answer plus its token count and rupee cost (₹0.41 at low effort, ₹0.69 at high, via the LiteLLM gateway)
- [x] The fake store returns any order by ID

Key learnings:

- The API is stateless and returns a list of content blocks; always check `stop_reason`.
- Cost = input tokens × input price + output tokens × output price; thinking counts as output.
- Current models reject `temperature`; `effort` is the control. Judge agents by pass rate, not one run.
- Deterministic seed data (fixed `TODAY`) keeps tests and evals stable.
- MongoDB is the one database: embed what is read together (shipment in order), reference what has its own lifecycle (returns).

Extra: a local test console at http://127.0.0.1:8000/ (orders, customer lookup, Ask Claude with cost per run, returns, re-seed).

## Upcoming

- Phase 1: First chat agent

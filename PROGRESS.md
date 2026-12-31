# Progress

Current phase: **Phase 0: Foundations and setup** (in progress)

## Phase 0

Status: 3 of 3 exit criteria pass; Atlas connection still open. Notes: [docs/notes/phase-0.md](docs/notes/phase-0.md)

- [x] `pytest` runs green (22 passed; 3 Atlas integration tests skipped until `MONGODB_URI` is set)
- [x] A script prints an answer plus its token count and rupee cost (₹0.41 at low effort, ₹0.69 at high, via the LiteLLM gateway)
- [x] The fake store returns any order by ID

Key learnings:

- The API is stateless and returns a list of content blocks; always check `stop_reason`.
- Cost = input tokens × input price + output tokens × output price; thinking counts as output.
- Current models reject `temperature`; `effort` is the control. Judge agents by pass rate, not one run.
- Deterministic seed data (fixed `TODAY`) keeps tests and evals stable.
- MongoDB is the one database: embed what is read together (shipment in order), reference what has its own lifecycle (returns).

Open: Atlas rejects the database user's credentials (`bad auth`). Fix the user or password in `.env`, then run `uv run python -m store.seed` and `uv run pytest -m integration`.

## Upcoming

- Phase 1: First chat agent

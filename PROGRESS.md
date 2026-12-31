# Progress

Current phase: **Phase 0: Foundations and setup** (in progress)

## Phase 0

Status: 2 of 3 exit criteria pass. Notes: [docs/notes/phase-0.md](docs/notes/phase-0.md)

- [x] `pytest` runs green (19 passed)
- [ ] A script prints an answer plus its token count and rupee cost (wiring verified; needs a real `ANTHROPIC_API_KEY`)
- [x] The fake store returns any order by ID

Key learnings:

- The API is stateless and returns a list of content blocks; always check `stop_reason`.
- Cost = input tokens × input price + output tokens × output price; thinking counts as output.
- Current models reject `temperature`; `effort` is the control. Judge agents by pass rate, not one run.
- Deterministic seed data (fixed `TODAY`) keeps tests and evals stable.

## Upcoming

- Phase 1: First chat agent

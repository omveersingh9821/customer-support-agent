# Progress

Current phase: **Phase 2: Tool use and the agent loop** (next). Phases 0 and 1 complete.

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

## Phase 1

Status: **complete**. All 3 exit criteria pass. Notes: [docs/notes/phase-1.md](docs/notes/phase-1.md)

- [x] A 10-turn conversation keeps context (live via LiteLLM: turn 10 recalled name, city and order ID from turn 1; ₹6.79 for 10 turns)
- [x] Replies stream on the test page (SSE: 15 chunks for one reply, first word at 2.5 s; Chat tab in the console)
- [x] Every message row has token count and cost (all 20 live rows; 49 offline tests pass)

Key learnings:

- The API is stateless: each turn re-sends the whole history, so input tokens and cost grow every turn (878 to 2,081 tokens over 10 turns).
- On Opus 5.5, history must be append-only: store the raw `content` blocks (thinking + signature) and freeze the system prompt, model and effort per conversation.
- Stream with SSE for time to first token; errors after the stream starts travel as events, not status codes.
- A context budget turns "chat got too long" into a deliberate handoff instead of runaway cost.
- Prompt rules (never invent, never take an OTP) held live, but they are requests; Phase 6 enforces them in code.

Stretch (not done yet): prompt caching on the stable prefix; measure ₹ per turn against the Phase 1 table.

## Upcoming

- Phase 2: Tool use and the agent loop

# Progress

Current phase: **Phase 3: RAG over seller policies** (next). Phases 0, 1 and 2 complete.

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

## Phase 2

Status: **complete**. All 4 exit criteria pass. Notes: [docs/notes/phase-2.md](docs/notes/phase-2.md) (detail: [docs/notes/detailed/phase-2-detailed.md](docs/notes/detailed/phase-2-detailed.md))

- [x] 18 of 20 WISMO eval cases pass: **20/20** on the hand-written loop (₹65.17 for the run, ₹3.26 per case)
- [x] Refuses order details before verification: enforced in code (`not_verified`), 4 eval cases + 6 unit tests
- [x] Trace log shows each step (model call, tool, input, output, latency): `traces` collection, streamed step events, "Agent steps" in the console
- [x] LangChain `create_agent` version passes the same cases: **20/20** (₹61.09); step-by-step mapping in the detailed notes

69 offline tests pass. Eval runs: `uv run python -m evals.run [--engine langchain]`.

Key learnings:

- An agent is a loop around `stop_reason`: `tool_use` means run tools and go again; `end_turn` means reply. Limits (8 steps, 90 s) and safe endings for `max_tokens` and `refusal` are part of the loop, not extras.
- The model only sees a tool's name, description and schema. Say *when* to call it. Return small, pre-computed results (dates formatted, `is_late` decided in code).
- Security lives in code: verification state is on the conversation, no tool takes a `customer_id`, and "not yours" looks the same as "doesn't exist".
- Errors are data (`error`, `message`, `next_step`), so the agent recovers by itself (courier outage → last known status).
- A multi-step turn is saved whole or not at all; every step is replayed next turn (append-only).
- Evals turn "seems fine" into a score, but a 20/20 can hide bugs: reading replies found the missing late flag. Every bug becomes an eval case.
- `create_agent` is the same loop as a graph (model node ↔ tools node, middleware for limits, `ToolRuntime` for hidden state).

Stretch (not done): rebuild on the Claude Agent SDK and compare. Phase 1 stretch (prompt caching) is still open and now worth more: ~2,000 tokens repeat on every step.


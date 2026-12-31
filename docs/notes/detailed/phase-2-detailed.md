# Phase 2 (detailed): tool use and the agent loop

The simple version, with pictures, is [../phase-2.md](../phase-2.md). This file is the technical record: design decisions, file map, numbers and edge cases.

## Exit criteria

| Criterion | Result |
| --- | --- |
| 18 of 20 WISMO eval cases pass | **20 / 20** on the hand-written loop (₹65.17 total, ₹3.26 per case) |
| Refuses to share order details before verification | Enforced in code (`not_verified` from every lookup tool), covered by 4 eval cases and 6 unit tests |
| Trace log shows each step: model call, tool, input, output, latency | `traces` collection, `agent.trace` logger, streamed `step`/`tool_call`/`tool_result` events, "Agent steps" in the console |
| LangChain version passes the same cases; can explain each `create_agent` step | **20 / 20** (₹61.09); step-by-step mapping below |

All numbers: Opus 5.5, effort `low`, through the LiteLLM gateway, store "today" = 31 Dec 2026, run on 1 Jan 2027.

## File map

| File | What it does |
| --- | --- |
| `agent/tools.py` | `ToolContext`, the 4 tools, pydantic input models, tool definitions built from them, `execute()` |
| `store/courier.py` | Fake courier tracking API; `COURIER_OUTAGE=Ekart,Shadowfax` or `all` simulates an outage |
| `agent/loop.py` | Hand-written loop: `run_loop()` generator, max 8 steps, 90 s turn timeout, trace |
| `agent/chat.py` | One turn: load history, run the loop, save every row and the trace |
| `store/chats.py` | `save_turn(rows, totals)`, `save_trace`, `get_traces`; `kind` on message rows |
| `agent/lc_agent.py` | Same agent on LangChain `create_agent` (used by the eval runner) |
| `agent/prompts/system.md` | New "Your tools" section: verify → look up → track → explain |
| `evals/cases.yaml`, `evals/run.py` | 20 cases and the runner (`--engine loop|langchain`, `--only`, `--show-trace`) |
| `tests/test_tools.py`, `tests/test_loop.py` | 20 offline tests (scripted fake Claude) |

## The loop, step by step (`agent/loop.py`)

1. Check the turn's time budget (90 s). Out of time: end `timeout`.
2. Stream one request: `params` (model, frozen system prompt, effort, fallbacks) + `tools=definitions()` + `messages + added` + `timeout=remaining`. Text deltas are yielded as they arrive.
3. Record a `model` step: stop reason, context tokens (input + cache read + cache write), output tokens, latency, cost, request ID.
4. `refusal` → end. `max_tokens` → end **without** running tools (a `tool_use` input may be truncated).
5. Append the assistant `content` verbatim (`model_dump(mode="json", exclude_none=True)`, thinking blocks and signatures included).
6. No `tool_use` blocks or stop reason ≠ `tool_use` → end `done`.
7. Run every `tool_use` block in the order given; any exception in our code becomes a `tool_crashed` error result. Each result is `{"type": "tool_result", "tool_use_id": ..., "content": json, "is_error"?}`. All results go back in **one** user message.
8. Loop. After 8 model calls, end `step_limit`.

The final event is `loop_end` with `end`, `final`, `added`, `trace`, `steps`, `latency_s`, `first_token_s`.

**Why a generator:** the same code serves SSE streaming (`/chat/stream`), the JSON endpoint (`/chat`) and the evals.

**Why the manual loop rather than the SDK's tool runner:** the roadmap asks for it (learning), and later phases need control the runner doesn't give cleanly: human approval before refunds (Phase 5), custom logging, and saving each step to MongoDB.

## Storage of a multi-step turn

Rows for one turn: `user/message`, then `assistant/tool_call` and `user/tool_result` pairs, then `assistant/message`. All are replayed to the API (append-only, as Phase 1 requires for preserved thinking); only `kind: message` rows are displayed. Rows from Phase 1 have no `kind` and are treated as messages.

Accounting on the final row:

| Field | Meaning |
| --- | --- |
| `context_tokens`, `output_tokens` | The **last** step's request and reply. The next turn computes `user_tokens = first_step_context − (context_tokens + output_tokens)`, which is correct because the last step's reply is the last thing in history. |
| `turn_context_tokens`, `turn_output_tokens` | Sums over all steps (what the turn was billed for) |
| `cost_usd`, `cost_inr` | Whole turn (all steps) |
| `steps`, `tools_used`, `first_token_s`, `latency_s` | For the console and analysis |

Conversation totals add the turn sums. `tool_call` rows carry their own step's tokens; tool result rows carry none.

**Nothing is saved unless the loop ended `done`.** A step-limit, timeout or max-tokens ending would leave a `tool_use` with no `tool_result`, and the next request would be rejected. The trace **is** saved for every ending, so failures can be debugged.

Verification state (`verified_customer_id`, `verify_failures`) is written to the conversation document immediately, even if the turn later fails. That's deliberate: it's a fact about the shopper, not part of the transcript.

## Tool design decisions

- **4 tools, roadmap names.** One change: `list_orders()` takes **no** `customer_id` (the roadmap sketch had one). The customer comes from `ToolContext`, so the model can never choose whose data it reads.
- **Definitions generated from pydantic models** (`Tool.definition()`), so validation and the schema the model sees can't drift. `Optional[str]` is flattened to `string` and left out of `required`. `additionalProperties: false` everywhere.
- **Descriptions say when to call**, not only what the tool does (recommended for recent Opus models, which call tools conservatively).
- **Results are trimmed and pre-computed:** dates as "2 Jan 2027", `eta_relative` ("in 2 days"), `is_late`, `days_late`, `status_meaning`; nulls dropped. The model never does date arithmetic.
- **Errors as data:** `{error, message, next_step}`. `is_error: true` is set for real failures (`not_verified`, `order_not_found`, `invalid_input`, ...) but **not** for `courier_unavailable`, which comes with a usable `last_known` status.
- **Same response for "doesn't exist" and "not yours":** prevents probing which order IDs exist.
- **Verification:** phone (normalised to the last 10 digits) plus an order ID owned by that phone's customer, or a matching email. The failure message never names the wrong part. Locked after 3 failures (`locked`).
- **Idempotency:** all four tools are read-only, so a retried or duplicated call is harmless. Phase 5's write tools (create return) will need idempotency keys.
- **Parallel calls:** run in the listed order. That matters when Claude sends `verify_customer` and `get_order` together: verify runs first, so `get_order` succeeds (covered by a test).

## Not used, and why

| Feature | Why not (yet) |
| --- | --- |
| `strict: true` on tools | Calls go through a LiteLLM gateway; not confirmed to pass through. Inputs are validated with pydantic instead. |
| `eager_input_streaming` | Same gateway concern; our tool inputs are tiny anyway. |
| Forced `tool_choice` (`any` / `tool`) | Returns a 400 on Opus 5.5; we steer with the prompt and descriptions. |
| SDK tool runner | Manual loop on purpose (see above). |
| Prompt caching | Phase 1 stretch, still open. ~2,000 tokens repeat on every step. |

## Numbers

Per-step tokens, `ofd-english` (verify → order → tracking → reply), hand-written loop: context 2,238 / 2,363 / 2,571 / 2,727, output 82 / 54 / 55 / 107. LangChain on the same case: 2,044 / 2,169 / 2,377 / 2,533.

| Engine | Pass | Total ₹ | ₹ / case | Avg s / case |
| --- | --- | --- | --- | --- |
| Hand-written loop | 20/20 | 65.17 | 3.26 | 6.1 |
| LangChain `create_agent` | 20/20 | 61.09 | 3.05 | 5.0 |

The ~194-token difference per request: our tool definitions are 1,974 characters of JSON versus 1,590 for the LangChain-generated ones (field descriptions, length limits, `additionalProperties`), which explains roughly 100 tokens. The rest is unexplained; candidates are the fallback beta parameters and schema formatting. The time difference is partly streaming overhead in our path, and runs are noisy.

Typical turn: 4 model calls, about 6 to 8 seconds, ₹3 to ₹4. Security cases cost less (1 to 2 calls, ₹0.8 to ₹1.8).

## `create_agent`, step by step

| Step | What LangChain does | Our loop's equivalent |
| --- | --- | --- |
| Build | `create_agent(model, tools, system_prompt, middleware, context_schema, checkpointer)` compiles a LangGraph graph with a `model` node and a `tools` node | `run_loop()` |
| Model node | Calls `ChatAnthropic` with the thread's messages and bound tools; appends the `AIMessage` | `open_stream(...)`, append assistant content |
| Edge | `AIMessage.tool_calls` non-empty → tools node; else end | `stop_reason == "tool_use"` check |
| Tools node | Runs each tool and appends a `ToolMessage` per `tool_call_id` | `tools.execute()` and `tool_result` blocks |
| Limit | `ModelCallLimitMiddleware(run_limit=8, exit_behavior="end")` | `for step in range(1, 9)` |
| Hidden state | `ToolRuntime[Context]` parameter, stripped from the schema the model sees (checked) | `ToolContext` passed by our code |
| Memory between turns | `InMemorySaver` checkpointer keyed by `thread_id` | MongoDB `messages` rows |
| Usage | `AIMessage.usage_metadata` per call; we sum them | `final.usage` per step |

Versions: langchain 1.7.1, langchain-anthropic 1.9.3, langgraph 1.3.6, anthropic 2.25.0. `ChatAnthropic(..., effort="low", base_url=ANTHROPIC_BASE_URL)`: `base_url` is the field alias of `anthropic_api_url` in this version. The LangChain path does not send the server-side fallback parameters.

Gaps in the LangChain version as written: no SSE streaming to the console, no MongoDB persistence (in-memory checkpointer), no per-step latency in its trace, no turn timeout. All solvable (stream modes, a MongoDB checkpointer in Phase 5, middleware), but they are extra work the hand-written loop already does.

## Eval design

- One fresh mongomock store per case, seeded identically; Atlas is never touched.
- Grading is deterministic: `include` groups (regex alternatives, case-insensitive, English and Hinglish forms), `exclude`, `tools`, `not_tools`, and the turn must end `done`.
- Cases with `env` (courier outage) run one at a time after the parallel batch, because environment variables are process-wide.
- Results go to `evals/results/` (git-ignored); scores are recorded in `PROGRESS.md`.
- Weakness: string matching can't judge tone or catch a wrong-but-matching fact. An LLM judge comes in Phase 8. Until then, read a sample of replies after each run (that's how the `is_late` bug was found).

## Bug log

| Bug | Found by | Fix | Eval |
| --- | --- | --- | --- |
| `list_orders` omitted `is_late`, so a late order was listed as "expected by 30 Dec" | Reading replies after a 20/20 run | Add `is_late: true` to late rows | `list-all-orders` now requires "late/delay/overdue" |

## Open questions

- Would `strict: true` and `eager_input_streaming` pass through the gateway? Test once before relying on them.
- With per-call costs around ₹1, caching the static prefix (system + tools) is the biggest cost lever. Measure in the Phase 1 stretch.
- The seed puts every pickup scan in Jaipur. Harmless for now; vary it when the courier fake grows.

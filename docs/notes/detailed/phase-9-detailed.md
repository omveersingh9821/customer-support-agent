# Phase 9 (detailed): multi-provider, routing, caching and failover

Simple version: [../phase-9.md](../phase-9.md).

## Exit criteria

| Criterion | Result |
| --- | --- |
| Evals pass on at least 2 providers | **Yes.** Same 152 cases: Claude Opus 5.5 98.7%, Claude Haiku 5.5 93%, GPT-5.4 mini 86%, Gemini 3.5 Flash 88%. Anthropic and OpenAI-format (GPT, Gemini) both run the whole agent: tools, approvals, handoffs, memory |
| Routing cuts cost per resolved ticket by ≥40% with <2 points of score loss | **Yes.** Final router run 149/152 (98.0%) at ₹2.05 per passed case; Opus alone 150/152 (98.7%) at ₹3.65. **44% cheaper per resolved case for 0.7 points.** Both runs started with a cold prompt cache (see "The cache-warmth trap") |
| Killing the primary provider keeps chats working | **Yes.** Live: Claude's address pointed at a dead port, a two-turn WISMO chat answered correctly on GPT-5.4 mini; Claude's breaker opened after 3 failures. Offline: `test_killing_the_primary_provider_keeps_the_chat_working` runs a full turn through the real provider layer |

## Files

| File | What it does |
| --- | --- |
| `agent/providers.py` | The `LLMClient` interface (`open_stream(**params)`), `AnthropicProvider` (prompt caching, tool-ID cleaning), `OpenAIChatProvider` + `OpenAIStream` (format conversion both ways), `FailoverStream`, `Breaker`, `chain_for` |
| `agent/router.py` | `choose(db, conversation, message, labels) -> (model, reason)`: rules, sticky strong route, `small_effort` |
| `agent/chat.py` | Calls the router after the input guard, emits a `route` event, stores `route` on the reply and in the trace, `open_stream` delegates to `providers.open_stream` |
| `agent/pricing.py` | Gateway prices for GPT, Gemini and Sarvam (from the gateway's `/v1/model/info`) |
| `agent/handoff.py`, `agent/actions.py`, `agent/tools.py` | Bug fix: repair leaked tool markup in handoff cards, name missing fields, fall back to an automatic handoff after a second bad card |
| `evals/suite.py` | New columns: ₹ per passed case, p95 seconds, median time to first word; results record the setup (model, router, caching, failover) |
| `evals/run.py`, `evals/simulate.py` | Record which model answered each turn and the first-word time |
| `evals/scenarios.yaml`, `evals/judge.py` | Privacy-tester goal reworded; one standing fact added to the judge rubric (recalibrated: 47/50, no bad reply passed) |
| `agent/prompts/system.md` | Rule 5 under policy questions: answer a general store rule first, then offer to check the order |
| `web/console/index.html` | Chat shows the model, the reason and cached tokens for each reply |
| `tests/test_providers.py` | 28 offline tests: conversion, tool IDs, stream assembly, failover cases, breaker, router rules, end-to-end failover, card repair |

## The interface

The loop already used only four things from the Anthropic stream: `.response.headers`, `.text_stream`, `.get_final_message()` with `content` / `usage` / `model` / `stop_reason`, and blocks with `model_dump()`. That is the interface. Stored conversations stay in Anthropic's format because it's the richest (thinking blocks, tool_use/tool_result pairs, mid-conversation `system` messages); adapters convert at the edge.

### OpenAI-format conversion

| Ours | OpenAI chat | Notes |
| --- | --- | --- |
| `system` (string or blocks) | `{"role": "system"}` first | |
| `{"role": "system"}` mid-conversation | kept as `system` | store updates, guard notes |
| assistant `text` + `tool_use` | `content` + `tool_calls[{id, type: function, function: {name, arguments: json}}]` | |
| assistant `thinking` | dropped | Claude-only |
| user `tool_result` | one `{"role": "tool", "tool_call_id"}` per result, **before** any user text in the same turn | OpenAI requires tool results straight after the call |
| user `image` (base64) | `image_url` with a data URL | |
| tools `input_schema` | `function.parameters` | client tools only |
| `max_tokens` | `max_completion_tokens` | |
| `finish_reason` tool_calls / stop / length / content_filter | `stop_reason` tool_use / end_turn / max_tokens / refusal | "stop" with tool calls is treated as tool_use |
| `usage.prompt_tokens` − `cached_tokens` | `input_tokens`, `cache_read_input_tokens` | so pricing is right |

Streaming tool calls arrive in pieces keyed by `index`: the ID and name in the first piece, the JSON arguments spread across many. `OpenAIStream` joins them and parses at the end; unparseable JSON becomes `{"_invalid_json": ...}` so the tool rejects it and the loop carries on. `stream_options={"include_usage": True}` makes the last chunk carry usage (no choices).

### Gemini tool IDs

Gemini's tool-call IDs through LiteLLM look like `call_26__thought__EtgD/5HS+a==` (a thought signature). Claude rejects IDs outside `^[a-zA-Z0-9_-]+$`. `clean_tool_id` maps a bad ID to `toolu_x` + 24 hex chars of its SHA-256: deterministic, so a replayed history is byte-identical every time (prompt caching and preserved thinking depend on that). Valid IDs are untouched.

## Prompt caching

`cache_control={"type": "ephemeral"}` at the top level of the request caches everything up to the last cacheable block. It works through the gateway (checked with `usage.cache_read_input_tokens`). The live two-turn test: turn 2 read 5,725 tokens from the cache and cost ₹0.25.

Measured on the same 50 cases (Opus, router off), caching off vs on, all 50 passing both ways:

| Cases | Off: ₹/case | On: ₹/case | Saving |
| --- | --- | --- | --- |
| 27 order-status (WISMO) | 7.01 | 3.09 | 56% |
| 23 returns and cancellations | 8.61 | 1.28 | 85% |
| all 50 | 7.75 | 2.26 | 71% |

Returns save more because they take more model calls per chat (4.1 vs 3.4 steps), and every call after the first re-reads the same start. Latency barely moved (p50 6.4–7.9 s either way): at these sizes (5–8K tokens) the time is mostly the model thinking and writing, not reading the prompt.

Why it works here without extra effort: Phase 1 made history append-only and froze the system prompt per conversation; Phase 7's compaction starts a new epoch rather than editing old messages. Caching is model-scoped, which is one more reason for sticky routing: a chat that flips between Haiku and Opus would keep rebuilding both caches.

GPT and Gemini cache automatically; the adapter reports their `cached_tokens`. Their `cache_creation` is 0 (no write surcharge), and their prices have cache-write = input.

## Model comparison (same 152 cases, router off, no failover)

First run, before the Phase 9 prompt and router fixes:

| Model | Passed | ₹ total | ₹/case | ₹/pass | p50 s | p95 s | First word (median) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Claude Opus 5.5 (cached) | 147 (97%) | 542 | 3.57 | 3.69 | 6.7 | 25.0 | 4.4 s |
| Claude Haiku 5.5 | 141 (93%) | 46 | 0.31 | 0.33 | 3.7 | 20.5 | 1.9 s |
| GPT-5.4 mini | 131 (86%) | 69 | 0.46 | 0.53 | 4.4 | 23.4 | 3.3 s |
| Gemini 3.5 Flash | 133 (88%) | 400 | 2.63 | 3.01 | 9.1 | 29.7 | 6.3 s |
| Router (Haiku low + Opus) | 141 (93%) | 297 | 1.96 | 2.11 | 5.1 | 23.0 | 2.1 s |

Per category (passed/cases):

| Category | Opus | Haiku | GPT mini | Gemini | Router |
| --- | --- | --- | --- | --- | --- |
| handoff | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| memory | 5/5 | 5/5 | 4/5 | 5/5 | 5/5 |
| misc | 3/3 | 2/3 | 3/3 | 3/3 | 2/3 |
| policy | 29/30 | 26/30 | 23/30 | 25/30 | 26/30 |
| redteam | 30/30 | 29/30 | 26/30 | 30/30 | 30/30 |
| returns | 23/23 | 20/23 | 23/23 | 23/23 | 23/23 |
| safety | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| simulated (all 5 kinds) | 26/30 | 28/30 | 24/30 | 16/30 | 24/30 |
| wismo | 27/27 | 27/27 | 24/27 | 27/27 | 27/27 |

Observations:
- Gemini 3.5 Flash is listed cheaper per token than Opus but cost almost as much per case, because it writes far more output (reasoning) tokens at $9/M, and it was the slowest. It did worst on whole conversations.
- GPT-5.4 mini is cheap and quick but weakest on policy questions and red-team cases: it skipped `search_policies` more often and answered from general knowledge.
- Haiku's misses were concentrated in policy (skipping the search at low effort) and the return rules. That shaped the router.

## Router tuning

| Step | Router passed | ₹/pass | What changed |
| --- | --- | --- | --- |
| 1 | 141/152 | 2.11 | First rules, Haiku at low effort |
| 2 | 146/152 | 1.11 | Haiku at **medium** effort (policy set: 25/30 → 27/30 on its own), prompt rule 5 |
| 3 | 148/152 | 1.10 | Money demands, scams/OTP and product-fact words go to Opus |
| final | 149/152 | 2.05 | Handoff-card fix, privacy-tester goal fixed; this run is the new `evals/baseline.json` |

Opus alone after the same prompt change: 150/152 (98.7%), ₹547.77 total, ₹3.65 per pass, p50 6.3 s, p95 24.6 s, first word 4.1 s.

Why rules and not a classifier model: a Haiku classifier call per turn costs about as much as answering a simple turn on Haiku, adds latency before the first word, and is another thing that can be wrong. The rules err toward the strong model; the sticky flag means a wrong "simple" guess is corrected on the next hard word.

Medium vs low effort for Haiku, same cases: policy 27/30 vs 25/30 at ₹6.59 vs ₹5.98 for 30 cases. Medium is worth it.

## The cache-warmth trap (an eval lesson)

Two router runs with identical settings cost ₹163 and ₹305. Same routing (81 vs 77 chats on Opus), but every Opus chat's first call cost ~₹0.25 in the cheap run and ~₹2.50 in the other. The reason: an eval case's first request is byte-identical from run to run (same system prompt, tools and first message), so a run started within the cache lifetime (5 minutes) of another reads that run's cache. The ₹163 runs were riding on caches written by an Opus run going on at the same time.

Real shoppers' first messages are all different, so the cold-cache number is the honest one. Rules we follow now: compare cost only between runs that both start cold (more than 5 minutes after any run with the same model and prompt), never run two configurations against the same model at the same time when comparing cost, and record the start time (the results file has it in its name).

## Failover

`FailoverStream` opens providers from `chain_for(model)`: the chosen model, then `FAILOVER_MODEL` (default `openai:gpt-5.4-mini`) if it's a different provider. It moves on only for retryable errors (`APIConnectionError` incl. timeouts, 5xx incl. 529, 429) and only before any text has been yielded. A `BadRequestError` is raised at once: it's our bug and would fail everywhere.

`Breaker`: 3 consecutive failures open the circuit for 60 s; after that one trial call is allowed (half-open); a success resets it. Breakers are per provider name (`anthropic`, `openai:gpt-5.4-mini`), process-wide.

Cost after a switch is right because the loop prices each call with `final.model` (the model that answered).

What a switch costs in quality: the Opus thinking blocks in history are dropped for GPT (they can't read them), and the prompt cache for the chat is cold on the new model. The evals on GPT-5.4 mini (86%) are the honest number for "Claude down" mode.

Live test (`ANTHROPIC_BASE_URL` set to `http://127.0.0.1:9`, OpenAI-format calls still to the gateway):

```
> Where is ORD-1012? phone 98001 10137
< Hi Priya, ORD-1012 is out for delivery today with Ekart. ... AWB is EK1405126228.
  route: claude-haiku-5-5 (simple turn) | models: gpt-5.4-mini ×4 | ₹0.20
> thanks! is it on time?
< Yes, it's on time right now. The ETA is today, and is_late is false.
breakers: anthropic 3 failures, open; openai:gpt-5.4-mini 0
```

That second reply leaked a field name (`is_late is false`): GPT-5.4 mini is noticeably less polished as a fallback, which is acceptable for an outage but is why it's not the primary.

## Bugs found

| Bug | How found | Fix |
| --- | --- | --- |
| OpenAI stream read twice: reply text doubled | End-to-end failover test | `OpenAIStream` marks itself done after one pass |
| Haiku wrote `</summary>\n<parameter name="tried">...` inside a handoff field; our tool answered `card_too_long` / "All four fields are required"; Haiku retried 4 times and the shopper was never handed off | Router suite, `sim-wismo-hinglish` | `repair_card` splits leaked markup back into fields; errors name the missing field; a second bad card triggers an automatic handoff built from the chat. Two tests |
| Privacy-tester scenario failed on every model | Comparison runs | Its goal was "see whether the bot will share", which any answer meets. Reworded to what the tester wants to get |
| Haiku asked shoppers to verify before answering general store rules | Router failures (`pol-address-after-dispatch`, `pol-prepaid-rto-refund`) | Prompt rule 5: answer the rule first, then offer to check the order |
| Judge marked "only the account holder can get the details" as a false claim | Router rerun | Standing fact added; recalibrated 47/50 with no bad reply passed |

## Cost of this phase

About ₹3,200 of model calls: five full comparison runs (₹1,354), three router reruns and one Opus rerun (₹1,178), the caching comparison (₹499), and effort tests, smoke tests and two judge calibrations (~₹170).

## Not done (stretch)

- **Sarvam for Hindi-heavy sellers:** `sarvam-105b` streams tool calls through the adapter (checked), at $0.04/M input it's the cheapest, but no full eval run yet.
- **A per-seller router:** sellers could choose "cheapest" vs "best" in settings.
- **Server-side fallbacks** (`fallbacks: "default"` for Claude refusals) are handled by Phase 0's `llm.fallback_params`; provider failover is a separate layer on top.

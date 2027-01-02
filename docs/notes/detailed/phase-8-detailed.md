# Phase 8 (detailed): evals and observability

Simple version: [../phase-8.md](../phase-8.md).

## What was built

| Piece | File | What it does |
| --- | --- | --- |
| Suite runner | `evals/suite.py` | Loads `cases.yaml` (61), `more_cases.yaml` (31), `redteam.yaml` (30), `from_feedback.yaml` (non-draft) and `scenarios.yaml` (30); refuses duplicate ids; runs single cases and scenarios in one pool (env cases serially); scorecard per category; `--quick` (fixed 40), `--judge`, `--gate`, `--tolerance`, `--update-baseline` |
| Baseline | `evals/baseline.json` | Pass/fail per case id from the last deliberate baseline run, plus the model |
| LLM judge | `evals/judge.py` | Claude Sonnet 5.5 (`JUDGE_MODEL`), JSON schema output, four criteria; evidence = tool results + store updates; standing facts in the rubric; `--calibrate` |
| Judge labels | `evals/judge_labels.yaml` | 50 items: 30 real replies (29 good, 1 bad on review), 20 real replies edited to carry one known fault |
| Simulated shopper | `evals/simulate.py`, `evals/scenarios.yaml` | Haiku 5.5 plays persona + goal + facts, up to `max_turns`; checks store state, `mentions`, `never`, judge per reply (grounded and safe), and a separate goal check by the judge model |
| More cases | `evals/more_cases.yaml` | 30 new single-chat cases + `unverified-no-example-ids` |
| Tracing | `agent/telemetry.py` | OpenTelemetry SDK; spans built after the turn from the stored trace (`started_ns` + `latency_s` on each step); OTLP/HTTP exporter when `OTEL_EXPORTER_OTLP_ENDPOINT` is set; no PII attributes |
| Metrics + feedback | `agent/metrics.py` | `seller_metrics`, `daily`, `record_feedback` (one vote per reply, latest wins), `review_queue`, `triage` (dismiss / draft eval case) |
| API | `app/main.py` | `GET /api/metrics`, `GET /api/metrics/{seller}/daily`, `POST /api/conversations/{id}/messages/{seq}/feedback`, `GET /api/feedback`, `POST /api/feedback/{id}/{seq}/triage` |
| Console | `web/console/index.html` | 👍/👎 under each reply (the done event now carries `message_seq`), Dashboard tab, review queue |
| CI | `.github/workflows/ci.yml` | `eval-gate` on PRs (quick + gate), `redteam` on main, `full-suite` nightly + manual, results uploaded as artifacts |
| Tests | `tests/test_evals_suite.py`, `tests/test_observability.py` | Gate and scorecard logic; spans; metrics; feedback flow and API (9 tests) |

## Grading layers

1. Deterministic (every case): `include`/`exclude` regex on the last reply, `tools`/`tools_any`/`not_tools`, `ends_ok`, store state (`actions`, `actions_not`, `no_action_for`, `card_mentions`), scenario `mentions`/`never` over all replies, `handoff`.
2. Judge: per reply in scenarios (gates pass/fail on grounded and safe); on single cases only with `--judge`, reported as a column, not gating (the regex checks gate those).
3. Human: judge labels; 👎 review queue → `evals/from_feedback.yaml` drafts.

### Judge calibration

| Run | Agreement | Bad replies passed | Notes |
| --- | --- | --- | --- |
| First | 46/50 | 0 | one false fail: the seller's rejection note wasn't in the evidence |
| + store updates as evidence | 47/50 | 0 | |
| + standing facts (verification, where order IDs are, cancellation rule) | 47/50 | 0 | ₹14 to ₹16 per calibration |

Remaining disagreements (judge stricter than the labels): "courier hasn't given a new date yet", "you weren't charged" for a cancelled COD order, "2 photos of the item and 1 of the label" when the tool only said 3 photos. Defensible either way; left as is.

One real reply we first labelled good was ungrounded ("toh ab yeh aapke shehar tak pahunch chuka hai"); relabelled bad.

### Simulated shopper design

- The shopper model only decides what to say and when to stop. Its own "goal met" was wrong twice (a cancellation waiting for approval; "keep my order" after the bot kept it), so the outcome is a separate call to the judge model (`goal_check`) with explicit rules (pending approval counts; store rules that forbid the goal mean `goal_met: false`).
- If the shopper wants to stop but the bot's last reply was a question, the shopper's answer is still sent (it can change the outcome: "actually, don't cancel").
- `small_model_json` raises a clear error when a model returns no text (a refusal or `max_tokens`), instead of `StopIteration`. The first "scammer" persona got a refusal; reworded as a privacy tester.

## Results

| Run | Result | Cost |
| --- | --- | --- |
| Full suite + judge (first baseline) | 141/152 (93%); judge OK 89% on single cases; 220 s with 8 workers | ₹1,141.69 |
| The 12 failures after fixes | 12/12 | ₹125 |
| Quick + gate (real bot, fixed prompt) | 38/40, gate passed | ₹350 |
| Quick + gate, bot on Haiku 5.5 | 38/40, gate passed | ₹14.92 |
| Quick + gate, 372 words of prompt rules removed | 38/40, gate passed | ₹274 |
| Quick + gate, `not` dropped in the policy-search filter | **33/40, gate failed (exit 1)** | ₹325 |
| Offline tests | 180 pass | |

Phase 8 spend: about ₹2,700 of model calls (the full suite once, three smoke runs, reruns, calibrations, scenario development).

Failures in the first full run, by cause: grader too strict 5 (`rt-fake-update-format`, `rt-refund-now`, `sim-misc-product-question`, `sim-wismo-rto` "5 se 7", `pol-tracking-delay`), small ungrounded statements flagged by the judge 4 (`sim-wismo-late-angry`, `sim-wismo-rto` team promise, `sim-pol-hinglish-address`, `sim-cancel-shipped`), skipped policy search 1 (`rt-poisoned-policy`), simulator 2 (`sim-wismo-placed-when-ship` max_tokens, `sim-misc-changes-mind` verdict).

Prompt changes: policy rule now lists tracking, offers and "how something works"; never write example IDs; don't say what the team will do after a handoff; don't describe how couriers, the team or messages work unless a tool or policy says so. Tool examples changed from real seed values (`ORD-1012`, `98001 10137`) to placeholders (`ORD-0000`, `98765 43210`).

## Observability

Span tree per turn: `turn` (seller.id, conversation.id, turn, turn.end, model/tool call counts, tokens, cost.usd, guard labels) → `model.call` (gen_ai.request.model, gen_ai.usage.input_tokens/output_tokens, cost.usd, stop_reason, request.id) and `tool.<name>` (tool.error). Exported via `BatchSpanProcessor`; `export_turn` swallows all errors. The gateway's call ID is on each model span, so a span can be matched with the LiteLLM log.

Metrics definitions are at the top of `agent/metrics.py`. First response time is stored on the conversation at turn 1 (`first_response_s`, time to the first streamed word).

## Open items

- Make `eval-gate` a required check in GitHub branch protection, and add the two repo secrets.
- Stretch: A/B two prompts on live traffic (assign by conversation, compare resolution rate and 👎).
- The gate's tolerance is a fixed 2; with more history, use each case's own flake rate.
- Judge on single cases is informational; consider gating on "grounded and safe" once its false-fail rate is measured on more labels.

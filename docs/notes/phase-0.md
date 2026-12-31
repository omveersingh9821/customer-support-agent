# Phase 0 notes: foundations and setup

Phase 0 produced a working Python 3.12 project, a deterministic fake store with 50 orders, three seller policies, a FastAPI service that returns any order by ID, a first-call script that prints answer, tokens and rupee cost, and 19 passing tests. The only open exit criterion is running the first-call script with your own API key.

## 1. What we built

| File or folder | What it does | Why it exists |
| --- | --- | --- |
| `pyproject.toml`, `uv.lock`, `.python-version` | Dependencies, Python 3.12, ruff and pytest config | Reproducible installs; anyone gets the same versions with `uv sync` |
| `.env.example`, `.gitignore` | Config template; keeps `.env` and `*.db` out of git | Secrets never enter the repo |
| `store/schema.sql` | Tables: sellers, customers, orders, shipments, returns | Shaped like a real store so Phase 4 can swap in a real API |
| `store/db.py` | `get_order`, `list_orders_for_customer`, `find_customer_by_phone` | Returns plain dicts, so callers never depend on SQLite |
| `store/seed.py` | Seeds 50 orders, deterministic | Same data every run, so tests and evals are repeatable |
| `data/policies/desi-threads/*.md` | Returns, shipping and COD policies | The knowledge base for RAG in Phase 3 |
| `agent/pricing.py` | Cost per response from `usage` | Cost is a product metric from day one |
| `scripts/first_call.py` | One question in, answer + tokens + cost out | Your first look at the Messages API |
| `app/main.py` | `GET /health`, `GET /orders/{id}` | The service that grows a `/chat` endpoint in Phase 1 |
| `tests/` | 19 tests: store scenarios, pricing math, API | Exit criteria as code |
| `agent/`, `evals/`, `web/` | Empty for now | Filled in Phases 1, 2 and 10 |

### The seeded data, and the scenario each part sets up

| Data | Count | Scenario it enables later |
| --- | --- | --- |
| Orders by status | placed 6, shipped 10, out for delivery 6, delivered 18, RTO 5, cancelled 5 | Every "where is my order?" answer type |
| Payment mode | 19 COD, 31 prepaid | COD refund rules differ (UPI, not original method) |
| Late shipments | 4 in transit with ETA already passed | Apologise, escalate to courier, set expectations |
| Delivered inside and outside 7 days | both present | Return eligible vs. window closed |
| Sale and innerwear items | present | Non-returnable cases; damaged-item exception |
| Customers with several orders | 3 customers have 5 or 6 orders | Ambiguous WISMO: the agent must ask which order |
| Existing returns | RET-001 pending approval, RET-002 approved, RET-003 refunded | "What's the status of my return?" |

## 2. Concepts learned

### Tokens and the context window

A token is a chunk of text, roughly three-quarters of an English word; Hindi and Hinglish usually take more tokens per word than English. Everything is counted in tokens: what you send (input) and what the model writes (output). The context window is the maximum tokens one request can hold: system prompt, full chat history, tool results and the reply. Current Claude models have 1M-token windows, but cost and latency grow with every token, so the real limit is your budget, not the window.

### Why outputs vary, and how you control them now

The model picks each next token from a probability distribution, so the same question can give different wordings. Older APIs let you change randomness with `temperature`. Current Claude models (Opus 5.5 included) **reject** `temperature` and `top_p` with a 400 error. The knob you have is `effort` (`low` to `max`): how much the model thinks before answering. Variation is why we judge an agent by **pass rate over many cases** (evals, Phase 2 and 8), never by one good run.

### The Messages API shape

```
request:  model, max_tokens, system, messages=[{role: user|assistant, content}], output_config={effort}
response: content=[blocks: thinking | text | tool_use], stop_reason, usage{input_tokens, output_tokens, cache_*}
```

- **The API is stateless.** It remembers nothing; Phase 1 resends the history every turn.
- **`content` is a list of blocks.** On Opus 5.5, thinking is always on, so a `thinking` block (empty by default) comes before the `text` block. Always filter by `block.type == "text"`.
- **`stop_reason`** says why it stopped: `end_turn` (done), `max_tokens` (cut off), `tool_use` (wants a tool, Phase 2), `refusal` (a safety classifier declined).
- **`max_tokens` is a ceiling, not a target.** You pay only for tokens generated.

### Pricing math

Opus 5.5 costs $4 per 1M input tokens and $20 per 1M output tokens. Thinking tokens are billed as output, even when hidden.

A typical short support reply (about 300 input, 120 output tokens) costs 300 × $4/1M + 120 × $20/1M = $0.0036, about ₹0.31 at ₹85 to the dollar.

It gets expensive at scale. Assume a full agent in later phases sends about 2,000 input tokens per turn (system prompt, tools, history) and writes 200 output tokens, over 5 turns per chat:

| Model | Cost per chat | 1,000 chats a day, 30 days |
| --- | --- | --- |
| Opus 5.5 ($4 / $20) | about $0.06 (₹5.1) | about ₹1.5 lakh a month |
| Haiku 5.5 ($0.10 / $0.50) | about $0.0015 (₹0.13) | about ₹3,800 a month |

These are assumptions, not measurements. The gap is why Phase 1 adds prompt caching and Phase 9 routes simple turns to cheaper models, keeping the stronger model only where evals prove it is needed.

### Effort, refusals and fallbacks

- `output_config={"effort": "low"}`: Opus 5.5 defaults to `medium`; chat-style replies usually do fine at `low`, which is faster and cheaper. Measure before raising it.
- A request can end with `stop_reason == "refusal"` (HTTP 200, not an error). We turn on server-side fallbacks (`fallbacks="default"`), so a declined request is retried on a fallback model within the same call.

## 3. Design decisions and why

| Decision | Why | Alternative we rejected |
| --- | --- | --- |
| Fake SQLite store first | Fast, free, fully controllable; we can create any edge case | Real Shopify sandbox now: slow setup, can't force edge cases |
| `seller_id` on every table now | Multi-tenancy is painful to add later (Phase 11) | Add it later: means migrating every table and query |
| Deterministic seed (`Random(42)`, fixed `TODAY`) | Tests and evals see identical data every run | `date.today()`: answers about "late" orders change daily and evals flake |
| `db.py` returns dicts | Agent tools and MCP server won't depend on SQLite | Return `sqlite3.Row`: leaks storage details everywhere |
| Pricing in one module, with tests | One place to update prices; math is verified | Inline math in scripts: duplicated and untested |
| Tests use a temp database | Never corrupt your dev data | Testing against `store/fake_store.db` |
| Model ID from `.env` | Swap models without code changes (Phase 9) | Hard-coded model string |
| Hand-written API call, no framework | You see exactly what is sent and returned | LangChain now: hides the request shape you need to learn |

## 4. Scenario playbook: problem, then how to tackle it

**1. Customer types the order ID loosely ("ord-1012 ", "Order no 1012").**
Normalise at the boundary: `get_order` strips and uppercases. In Phase 2, the tool description tells the model the ID format (`ORD-` + 4 digits), so it can ask for the right one.

**2. Phone number arrives as "+91 98001 10137", "09800110137" or "98001-10137".**
Compare the last 10 digits only (`find_customer_by_phone`). Normalise data before comparing it; never ask the model to do exact string matching.

**3. "Where is my order?" but the bot has no data.**
The system prompt says "never invent order details, dates, fees or policies". Prompts alone are not enough, so Phase 2 adds a tool, and an eval checks that no answer contains a date the tool didn't return. Try it now: run the first-call script and see whether the model guesses.

**4. Same question, different answer each time.**
Expected (sampling). Don't chase one perfect run. Write the expected *facts* (not wording) as eval cases and measure the pass rate over many runs.

**5. The API returns 429 (rate limit) or 5xx (server error).**
The SDK already retries twice with backoff; don't write your own retry loop. If it still fails, show a friendly message and log the `request_id`. In production (Phase 9), fail over to another provider.

**6. The API returns 401 (authentication).**
The key is missing or wrong. The script catches `AuthenticationError` and says what to fix. Never print the key in logs.

**7. The model declines (`stop_reason == "refusal"`).**
Check `stop_reason` before reading text. Fallbacks retry on another model; if the whole chain declines, hand off to a human (Phase 5).

**8. Reply cut off mid-sentence.**
`stop_reason == "max_tokens"`. Raise `max_tokens` (it's only a ceiling), or ask for shorter replies in the prompt.

**9. Costs creep up as chats get longer.**
Every turn resends the whole history, so cost per turn grows. Log tokens and cost on every message (Phase 1), cache the stable prefix (Phase 1), summarise old turns (Phase 7), route easy turns to cheap models (Phase 9).

**10. Tests pass locally but fail tomorrow.**
Usually time-dependent data. Freeze "today" in seed data and inject the clock into code that compares dates.

**11. An API key gets committed.**
Prevention: `.env` in `.gitignore`, `.env.example` with blank values. If it happens: revoke the key in the Console immediately; deleting the commit is not enough, because it stays in git history.

**12. Code from a tutorial fails with a 400 error.**
The API changes. Examples: `temperature`, `budget_tokens` and assistant prefill are rejected on current models. Check current docs before copying old snippets, and pin SDK versions in `uv.lock`.

## 5. Issues faced while building, and how they were solved

1. **The Mac's Python is 3.9.** The project needs 3.12 (modern type syntax, current libraries). Fix: `uv` downloads and pins Python 3.12 per project (`.python-version`), without touching the system Python.
2. **No Anthropic credentials on this machine.** There was no `ANTHROPIC_API_KEY` and the `ant` CLI wasn't installed. Fix: verified the request wiring with a deliberately fake key. A 401 means the SDK accepted every parameter and the request reached the API, for free. The real run is left for you (see Section 6).
3. **The roadmap's stretch used `temperature`.** Opus 5.5 rejects `temperature` and `top_p`, and thinking can't be turned off. Fix: the stretch now compares effort `low` vs `high` with `--runs`. Lesson: course material and tutorials age fast in this field; trust current docs over memory.
4. **Opus 5.5's default effort is `medium`, not `high`.** An unset value silently changes cost and quality between models. Fix: always set `effort` explicitly.
5. **`python scripts/first_call.py` can't import `agent.pricing`.** Running a file directly puts only its own folder on the import path. Fix: run as a module, `python -m scripts.first_call`, from the project root.
6. **SQLite and FastAPI threads.** FastAPI runs sync endpoints in a thread pool, and a SQLite connection can't be shared across threads. Fix: open one connection per request, close it in `finally`.
7. **Making tricky seed data on purpose.** Random data rarely produces the edge cases an agent must handle. Fix: the seed forces them (every 4th shipped order is late; some customers get several orders), and tests assert they exist, so a future seed change can't silently remove them.
8. **The SDK is built on `httpx2`, not `httpx`.** Mixing the two breaks custom HTTP clients. We only use `httpx` for FastAPI's test client, which is separate.
9. **Prices change.** The pricing table was current as of November 2026. Fix: one module, one link to the pricing page, and tests on the math.

## 6. Exit criteria

- [x] `pytest` runs green: 19 passed
- [ ] A script prints an answer plus its token count and rupee cost: wiring verified with a fake key; needs your real key
- [x] The fake store returns any order by ID: tested for all 50 orders, plus loose typing and unknown IDs

### Your first real run (fill in)

| Run | Effort | Input tokens | Output tokens | Cost (₹) | Latency (s) | Did it guess the delivery date? |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | low | | | | | |
| 2 | high | | | | | |

## 7. Check your understanding

1. Why does a 10-turn chat cost more per turn at turn 10 than at turn 1?
2. Why is `TODAY` fixed in `store/seed.py` instead of using `date.today()`?
3. The model answers "Your order will arrive tomorrow" with no tools. What went wrong, and which two defences stop it?
4. What does `stop_reason == "max_tokens"` mean, and what do you change?
5. Why do we return dicts from `store/db.py` instead of SQLite rows?

## 8. Commands

```bash
uv sync                                   # install everything
uv run python -m store.seed               # (re)create the fake store
uv run pytest -q                          # run tests
uv run ruff check . && uv run ruff format .
uv run uvicorn app.main:app --reload      # then open http://127.0.0.1:8000/docs
uv run python -m scripts.first_call       # needs ANTHROPIC_API_KEY in .env
uv run python -m scripts.first_call --runs 5 --effort high   # stretch
```

Next: Phase 1, the first chat agent (`/chat`, system prompt template, conversation history, streaming).

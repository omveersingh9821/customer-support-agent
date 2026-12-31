# Phase 0 notes: foundations and setup

Phase 0 produced a working Python 3.12 project, a deterministic fake store with 50 orders, three seller policies, a FastAPI service that returns any order by ID, a first-call script that prints answer, tokens and rupee cost, and 22 passing tests. The store runs on MongoDB (Atlas in development, an in-memory fake in tests). Atlas is connected and seeded; all exit criteria pass. A local test console UI lets you exercise everything from a browser.

## 1. What we built

| File or folder | What it does | Why it exists |
| --- | --- | --- |
| `pyproject.toml`, `uv.lock`, `.python-version` | Dependencies, Python 3.12, ruff and pytest config | Reproducible installs; anyone gets the same versions with `uv sync` |
| `.env.example`, `.gitignore` | Config template; keeps `.env` and `*.db` out of git | Secrets never enter the repo |
| `store/db.py` | MongoDB client, indexes, `$jsonSchema` validators, `get_order`, `list_orders_for_customer`, `find_customer_by_phone` | Returns plain dicts without `_id`, so callers never depend on MongoDB types |
| `store/seed.py` | `build_documents()` (pure, no database) and `seed(db)` | Same data every run, so tests and evals are repeatable |
| `data/policies/desi-threads/*.md` | Returns, shipping and COD policies | The knowledge base for RAG in Phase 3 |
| `agent/pricing.py` | Cost per response from `usage` | Cost is a product metric from day one |
| `scripts/first_call.py` | One question in, answer + tokens + cost out | Your first look at the Messages API |
| `app/main.py` | `GET /health`, `GET /orders/{id}` | The service that grows a `/chat` endpoint in Phase 1 |
| `tests/` | 22 unit tests (in-memory mongomock) + 3 integration tests (real Atlas, `-m integration`) | Exit criteria as code |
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

### MongoDB basics used here

- **Documents and collections.** A document is a JSON-like record (BSON); a collection holds documents. No fixed schema unless you add a validator.
- **Embed or reference?** Embed data that is read together and belongs to one parent (shipment in order). Reference data with its own lifecycle or that grows unbounded (returns, later chat messages).
- **Indexes** make reads fast and enforce uniqueness (`order_id`). Without one, MongoDB scans the whole collection.
- **One `MongoClient` per process.** It holds a connection pool; creating one per request wastes connections.
- **Atlas** is MongoDB's hosted service. From Phase 3, Atlas Vector Search stores policy embeddings in the same cluster.

## 3. Design decisions and why

| Decision | Why | Alternative we rejected |
| --- | --- | --- |
| Fake store in our own MongoDB first | Fully controllable; we can create any edge case | Real Shopify sandbox now: slow setup, can't force edge cases |
| MongoDB as the one database | Orders and chat messages are naturally documents; Atlas Vector Search keeps RAG in the same database (Phase 3) | Postgres + pgvector: also fine; one fewer system to learn wins here |
| Shipment embedded in the order | One shipment per order, always read together: one query answers WISMO | Separate `shipments` collection: an extra lookup on every question |
| Returns as their own collection | Own lifecycle and approvals (Phase 5); can be several per order | Embedded array: grows unbounded and is awkward to update by status |
| Stored `phone_digits` field | Phone lookup becomes an indexed exact match | Regex on `phone` at query time: slow, can't use an index well |
| `seller_id` on every table now | Multi-tenancy is painful to add later (Phase 11) | Add it later: means migrating every table and query |
| Deterministic seed (`Random(42)`, fixed `TODAY`) | Tests and evals see identical data every run | `date.today()`: answers about "late" orders change daily and evals flake |
| `db.py` returns dicts without `_id` | Agent tools and MCP server won't depend on MongoDB; `ObjectId` isn't JSON-serialisable | Return raw documents: leaks `_id` into API responses and prompts |
| Pricing in one module, with tests | One place to update prices; math is verified | Inline math in scripts: duplicated and untested |
| Unit tests on mongomock, integration tests on Atlas | Unit tests are instant and offline; a few real tests catch what the fake can't (validators) | Every test on Atlas: slow, needs network, can clash with dev data |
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

**13. `TypeError: ObjectId is not JSON serializable` in an API response.**
MongoDB adds an `_id` (`ObjectId`) to every document. Project it out (`{"_id": 0}`) in every read, and keep your own business IDs (`order_id`) with a unique index.

**14. A query is slow once there are lakhs of orders.**
Check it uses an index (`.explain()`). Index the fields you filter and sort on, in that order: `{customer_id: 1, created_at: -1}` serves "this customer's orders, newest first". From Phase 11, lead compound indexes with `seller_id`.

**15. Someone writes `status: "Delivered"` or `amount_inr: "1299"`.**
MongoDB accepts anything by default. Validate at the boundary (Pydantic models from Phase 1) and in the database (`$jsonSchema` validators), so bad data fails loudly.

**16. Atlas connection times out.**
Usually the network access list: Atlas blocks IPs it doesn't know. Add your current IP in Atlas, Security, Network Access. A wrong password gives an authentication error instead; special characters in the password must be URL-encoded in the URI.

**17. One seller's query returns another seller's orders.**
MongoDB has no row-level security. Every query must include `seller_id`; Phase 4 and 11 enforce this in the data-access layer and prove it with tests.

## 5. Issues faced while building, and how they were solved

1. **The Mac's Python is 3.9.** The project needs 3.12 (modern type syntax, current libraries). Fix: `uv` downloads and pins Python 3.12 per project (`.python-version`), without touching the system Python.
2. **No Anthropic credentials on this machine.** There was no `ANTHROPIC_API_KEY` and the `ant` CLI wasn't installed. Fix: verified the request wiring with a deliberately fake key. A 401 means the SDK accepted every parameter and the request reached the API, for free. The real run is left for you (see Section 6).
3. **The roadmap's stretch used `temperature`.** Opus 5.5 rejects `temperature` and `top_p`, and thinking can't be turned off. Fix: the stretch now compares effort `low` vs `high` with `--runs`. Lesson: course material and tutorials age fast in this field; trust current docs over memory.
4. **Opus 5.5's default effort is `medium`, not `high`.** An unset value silently changes cost and quality between models. Fix: always set `effort` explicitly.
5. **`python scripts/first_call.py` can't import `agent.pricing`.** Running a file directly puts only its own folder on the import path. Fix: run as a module, `python -m scripts.first_call`, from the project root.
6. **Switching from SQLite to MongoDB mid-phase.** The first version used SQLite; MongoDB was chosen as the single database for the whole project. Fix: kept `store/db.py`'s function names and the seed's random-number order, so callers barely changed and the data is identical (ORD-1012 is still Priya's Ekart kurta, same AWB). Lesson: a thin data-access layer makes a database swap cheap.
7. **Making tricky seed data on purpose.** Random data rarely produces the edge cases an agent must handle. Fix: the seed forces them (every 4th shipped order is late; some customers get several orders), and tests assert they exist, so a future seed change can't silently remove them.
8. **The SDK is built on `httpx2`, not `httpx`.** Mixing the two breaks custom HTTP clients. We only use `httpx` for FastAPI's test client, which is separate.
9. **mongomock can't run `$jsonSchema` validators.** Creating a collection with a validator raises `NotImplementedError` in the fake. Fix: `ensure_schema(db, validators=False)` in unit tests; integration tests on real Atlas prove the validator rejects a bad status.
10. **Dates in MongoDB.** BSON has datetimes, not dates, and drivers return naive datetimes by default. Fix: store UTC midnight for each date and create the client with `tz_aware=True`, so comparisons never mix naive and aware times.
11. **`insert_many` mutates your dicts.** PyMongo adds `_id` to each dict you insert. Fix: insert copies, so `build_documents()` stays pure and comparable.
12. **API calls go through a company LiteLLM gateway.** `ANTHROPIC_BASE_URL` in `.env` points the SDK at a LiteLLM proxy instead of api.anthropic.com. It worked unchanged (same SDK, same parameters), but the response had no Anthropic `request-id` header, so the script printed `request_id=None`. Fix: read headers via `with_raw_response` and fall back to `x-litellm-call-id`. Gateway model names can also be aliases set by the LiteLLM admin, so cost lookup tries the reported name, then the configured one, and prints "cost unknown" rather than crashing (`estimate_cost_usd`). Lessons: a gateway is a real architecture choice (Phase 9 covers it); our computed cost is list price, while the gateway may bill differently; check gateway support before relying on newer API features.
13. **Atlas said `bad auth : authentication failed`.** The server was reachable, so the network access list was fine; the URI format was valid (checked without printing it). That leaves the credentials: the database user's name or password didn't match. Fixed by correcting the database user's credentials in `.env`; the integration tests then passed. Common causes: using your Atlas account login instead of a database user, a password changed after copying the URI, or a user created less than a minute ago.
14. **Prices change.** The pricing table was current as of November 2026. Fix: one module, one link to the pricing page, and tests on the math.

## 6. Test console UI

`uv run uvicorn app.main:app --reload`, then open http://127.0.0.1:8000/. One page, served by the same FastAPI app (`web/console/index.html`, no build step):

| Tab | What you can test |
| --- | --- |
| Header | Store and LLM status: Atlas or in-memory, order count, model, gateway host. Never shows keys. |
| Orders | Scenario counts (late shipments, COD, return window), search and filters, order detail with customer, shipment and returns, "Ask Claude about this order" |
| Customer lookup | Phone normalisation (`+91 98001 10137`, `09800110137`, `98001-10137` all find Priya) and multi-order customers |
| Ask Claude | Preset scenarios (WISMO, COD fee, sale return, late order, prompt injection, off-topic), effort picker, answer with tokens, ₹ cost, latency, call ID; a session table to compare runs |
| Store tools | Returns list, re-seed button, connection details, link to `/docs` |

Design notes: the Claude call moved to `agent/llm.py`, shared by the CLI and the UI. MongoDB errors come back as readable 503s instead of crashes. All database and model text is inserted with `textContent`, so a malicious product name or model answer can't run script in the page. Without Atlas, `STORE_BACKEND=memory` runs the UI on a seeded in-memory store.

## 7. Exit criteria

- [x] `pytest` runs green: 22 passed (3 integration tests skipped until `MONGODB_URI` is set)
- [x] A script prints an answer plus its token count and rupee cost: ₹0.41 at low effort, ₹0.69 at high
- [x] The fake store returns any order by ID: tested for all 50 orders, plus loose typing and unknown IDs

### Your first real run (fill in)

| Run | Effort | Input tokens | Output tokens | Cost (₹) | Latency (s) | Did it guess the delivery date? |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | low | 153 | 209 | 0.41 | 3.1 | No: said it can't see orders, suggested the tracking link |
| 2 | high | 153 | 378 | 0.69 | 5.1 | No: same answer, more words |
| 3 | low (COD question) | 143 | 164 | 0.33 | 2.2 | No: asked for pincode and order value instead of inventing the ₹49 fee |

What this shows: on a simple question, `high` effort spent 1.8x the output tokens, 1.7x the cost and 1.65x the latency for no better answer. Start at `low` and raise effort only where an eval proves it helps. Note that input was only about 150 tokens; output (including hidden thinking) dominated the cost here. In Phase 1 the system prompt and history make input grow fast.

## 8. Check your understanding

1. Why does a 10-turn chat cost more per turn at turn 10 than at turn 1?
2. Why is `TODAY` fixed in `store/seed.py` instead of using `date.today()`?
3. The model answers "Your order will arrive tomorrow" with no tools. What went wrong, and which two defences stop it?
4. What does `stop_reason == "max_tokens"` mean, and what do you change?
5. Why do we return dicts without `_id` from `store/db.py`?
6. Why is the shipment embedded in the order, but returns kept in their own collection?

## 9. Commands

```bash
uv sync                                   # install everything
uv run python -m store.seed               # (re)create the fake store in Atlas (needs MONGODB_URI)
uv run pytest -q                          # unit tests (in-memory MongoDB)
uv run pytest -m integration -q           # integration tests against Atlas
uv run ruff check . && uv run ruff format .
uv run uvicorn app.main:app --reload      # test console: http://127.0.0.1:8000/  API docs: /docs
STORE_BACKEND=memory uv run uvicorn app.main:app --reload   # same, without Atlas
uv run python -m scripts.first_call       # needs ANTHROPIC_API_KEY in .env
uv run python -m scripts.first_call --runs 5 --effort high   # stretch
```

Next: Phase 1, the first chat agent (`/chat`, system prompt template, conversation history, streaming).

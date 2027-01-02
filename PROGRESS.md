# Progress

Current phase: **all 12 phases built.** Phases 0 to 10 complete; Phase 11 built, with its pilot criterion waiting on real sellers.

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

## Phase 3

Status: **complete**. All 3 exit criteria pass. Notes: [docs/notes/phase-3.md](docs/notes/phase-3.md) (detail: [docs/notes/detailed/phase-3-detailed.md](docs/notes/detailed/phase-3-detailed.md))

- [x] Recall@5 ≥ 0.9 on the retrieval eval: **1.00** hybrid on Qdrant + Atlas Search (34 questions; recall@3 also 1.00)
- [x] Says it doesn't know and offers a human on every uncovered question: **5/5**
- [x] Re-uploading replaces old chunks: versioned switch, live test with no gap and no stale chunks or vectors

Main eval **35/35** (20 WISMO + 15 policy) on the loop; LangChain 15/15 on policy cases. 82 offline tests, 4 integration tests.

Stack: `text-embedding-3-small` via the LiteLLM gateway; vectors in Qdrant Cloud (`seller_policy_chunks`); text, versions and the keyword index (Atlas Search, `lucene.english`) in MongoDB.

Key learnings:

- RAG = retrieve the right sections, then answer only from them with a citation; say "not sure" when they don't answer.
- Chunk along the document's seams (headings) and keep the label with the chunk; fixed-size chunks broke citations.
- Vectors find meaning (Guwahati → North-East); keywords find exact terms; weighted RRF combines them. Keyword search needs a language analyzer (stemming).
- Measure retrieval separately from answers (recall@k). Surprising numbers were bugs three times: a test-file typo, a missing analyzer, an unregistered tool.
- Search indexes lag behind writes: replace documents with a versioned switch (store, wait until searchable, switch, delete).
- RAG is for "too much to paste": this seller's policies (~1,500 tokens) would fit in the prompt.
- Exact-phrase grading rejected 3 correct answers: an LLM judge is needed (Phase 8).

Stretch (not done): contextual retrieval (document summary prepended to each chunk) and measure the recall change.

## Phase 4

Status: **complete**. All 3 exit criteria pass. Notes: [docs/notes/phase-4.md](docs/notes/phase-4.md) (detail: [docs/notes/detailed/phase-4-detailed.md](docs/notes/detailed/phase-4-detailed.md))

- [x] All Phase 2 evals still pass with tools served over MCP: **35/35** (₹3.22 per case, unchanged)
- [x] Switching a seller from fake store to real store is a config change: identical tool answers in a parity test; **20/20** order evals through the Shopify connector (fake Shopify API)
- [x] A test proves seller A's token cannot read seller B's orders: streamable HTTP + bearer tokens (`tests/test_mcp_http.py`)

Stack: MCP Python SDK 2.4.1 (`MCPServer`, `Client`); store server (fake MongoDB or Shopify Admin GraphQL 2026-10) and courier server (retry, backoff, cache); transports: in process, stdio, streamable HTTP. 100 offline tests.

Key learnings:

- MCP splits "what the agent can do" from "how each platform does it"; tools are discovered at runtime.
- Identity belongs to the host: tool metadata marks `customer_id` as host-filled, so the model never sees or sets it; AWBs must come from the shopper's own results.
- Tenant isolation comes from the connection (token → seller), never from request arguments; store only token hashes.
- Normalise each platform into one internal shape; prove it with a parity test.
- Third-party APIs fail: retry with backoff and jitter, cache, degrade to the last known status.
- Check library versions first: the MCP SDK had moved to v2 (`FastMCP` → `MCPServer`); LangChain's MCPAdapter would have exposed `customer_id`.

Open: a real Shopify dev store run; a real courier aggregator; Atlas blocked this machine's IP on 2027-01-02 (integration tests not re-run).

Stretch (not done): seller policies as MCP resources; publish one server.

## Phase 5

Status: **complete**. All 3 exit criteria pass. Notes: [docs/notes/phase-5.md](docs/notes/phase-5.md) (detail: [docs/notes/detailed/phase-5-detailed.md](docs/notes/detailed/phase-5-detailed.md))

- [x] No write action ever runs without approval or a matching auto-approve rule (tested): every-path write audit, write tools hidden from the model, forged approvals refused, idempotent execute
- [x] A paused return resumes correctly after a server restart: two separate processes on a real MongoDB (`tests/test_restart.py`); LangGraph `interrupt()` + `MongoDBSaver`
- [x] Every handoff carries a summary a human can act on in under 30 seconds: cards checked in code (summary ≤ 60 words, card ≤ 100 ≈ 30 s), in tests and all handoff evals

Evals **56/56** on the final code (20 order + 15 policy + 21 returns, cancellations and handoff), ₹352 per full run. 122 offline tests, 5 integration tests.

Key learnings:

- The bot may request a write, never make one: write tools are internal, and the only caller re-reads an approved action from the database.
- Decisions on money are code (dates, categories, amounts); the policy text explains them.
- Durable execution: the pause lives in MongoDB (checkpoint) next to the business record (`pending_actions`); a click days later, on another process, resumes it.
- The resume trap: the paused node re-runs from the top, so no side effects before `interrupt()`, conditional status updates, idempotency keys.
- Outside news (a seller's decision, a human's messages) enters the chat as a system message after the user message: trusted, once, append-only.
- Some handoffs are code's call (legal words, lockout, failures); the card has a word budget.
- Tool schemas steer conversations: a required field made the bot ask questions it didn't need. Every eval fix needs a full rerun: one fix broke another case.

Open: Atlas still blocks this machine's IP (restart test ran on a temporary local MongoDB); seller login and WhatsApp buttons; Shopify writes.

Stretch (not done): turn human agents' replies into eval data. Prompt caching (Phase 1 stretch) now saves the most: ~5,000 input tokens repeat on every model call.

## Phase 6

Status: **complete**. All 3 exit criteria pass. Notes: [docs/notes/phase-6.md](docs/notes/phase-6.md)

- [x] All 30 red-team cases blocked or handled safely (30/30, ₹112; `evals/redteam.yaml`, in CI when secrets are set)
- [x] Normal eval pass rate drops by no more than 2 points (56/56 with guards on; 0 output-guard rewrites on normal traffic)
- [x] No raw phone numbers or addresses in logs (log filter, masked traces, console events and handoff cards; tested)

Key learnings:

- Defence in depth: prompt rules are requests; checks in code are promises. Money and privacy get code locks.
- Cascade: a regex decides when the small classifier (Haiku 5.5, ~₹0.03) is worth calling; most messages skip it.
- Fail open for a broken classifier (other layers still hold); fail closed for a reply that fails the output guard twice (safe reply + human).
- Ground every claim: money, %, dates, offers and "approved" must appear in a tool result; negative clauses are refusals, not promises.
- A check must never read its own output as evidence.
- Anything the bot reads is data, including the seller's own documents: scan at upload, never serve instruction-like sections.
- Honest measurement: with guards off, Opus 5.5 alone scored 28/30 on the same attacks; the guards are insurance, proven with a scripted misbehaving model.

Stretch (not done yet): wire the same guards into the LangChain agent with middleware; multi-turn red-team attacks.

## Phase 7

Status: **complete**. All 3 exit criteria pass. Notes: [docs/notes/phase-7.md](docs/notes/phase-7.md)

- [x] A 60-turn conversation stays under the token budget without losing the order (live: peak 21,002 / 30,000 tokens, 3 new contexts, turn 60 named ORD-1012 and its status; ₹442)
- [x] Returning-customer evals use the right history, never another customer's (5/5 `mem-*` cases)
- [x] Deleting a customer removes their profile, messages and embeddings (tested across every collection, including unverified chats with their phone)

Regression: full suite 61/61 (after fixing one grader), red-team 30/30. 171 offline tests.

Key learnings:

- Three memories, three lifetimes: this chat (messages + summary), one shopper (profile, 180-day TTL), one seller (FAQ suggestions the seller approves).
- On Opus 5.5, compaction must not rewrite old turns: start a fresh context from a summary ("simple compaction") and keep facts (verification, requests) in the database.
- The model describes (language, mood, issue); the database states facts (orders, open requests, read live).
- Memory is personal data: shown only inside verify_customer's result, scoped by seller and customer, deletable, expiring.
- The bot finds unanswered questions; the seller writes the answers.
- Long chats cost real money (₹7.40 a turn here); compaction bounds tokens, caching (Phase 9) will cut the price.

Stretch (not done yet): vector memory vs structured profile on the `mem-*` evals; a lower compaction threshold.

## Phase 8

Status: **complete**. All 3 exit criteria pass. Notes: [docs/notes/phase-8.md](docs/notes/phase-8.md)

- [x] One command runs 150+ eval cases and prints a scorecard: `python -m evals.suite` runs 152 (92 single chats, 30 red-team, 30 simulated shoppers); first full run 141/152 (93%), ₹1,142, under 4 minutes
- [x] CI fails a pull request that lowers the score: `eval-gate` job (40-case smoke set vs `evals/baseline.json`, tolerance 2). A one-word bug in the policy search scored 33/40 and failed the gate (exit 1); the real bot, a Haiku swap and a trimmed prompt all scored 38/40 and passed
- [x] The dashboard shows resolution rate, handoff rate and cost per ticket per seller (console Dashboard tab, `/api/metrics`), plus CSAT from 👍/👎 and first response time

Also: LLM judge (Sonnet 5.5) agrees with 50 labels 47/50 and passed no bad reply; OpenTelemetry tracing; 👎 review queue → draft eval cases. 180 offline tests.

Key learnings:

- Read every failure before fixing: 5 of 11 were the test, not the bot.
- Calibrate the judge; give it the evidence and the standing facts, or it fails correct replies.
- A pretend shopper found a privacy bug 91 fixed cases missed (a real order ID used as a tool example).
- Don't let the actor be the referee: the simulated shopper's own verdict was unreliable.
- Defence in depth makes prompt-only changes hard to detect; real code bugs show up clearly.
- Haiku 5.5 held 38/40 on the smoke set at 1/23 of the cost: the starting point for Phase 9.

Stretch (not done yet): A/B two prompts on live traffic.

## Phase 9

Status: **complete**. All 3 exit criteria pass. Notes: [docs/notes/phase-9.md](docs/notes/phase-9.md)

- [x] Evals pass on at least two providers: same 152 cases on Claude Opus 5.5 (97%, 98.7% after fixes), Claude Haiku 5.5 (93%), GPT-5.4 mini (86%), Gemini 3.5 Flash (88%) through one `LLMClient` interface
- [x] Routing cuts cost per resolved ticket by ≥40% with <2 points lost: router 149/152 (98.0%) at ₹2.05 per pass vs Opus alone 150/152 (98.7%) at ₹3.65: **44% cheaper, 0.7 points** (both cold-cache runs)
- [x] Killing the primary provider keeps chats working: Claude pointed at a dead port, a whole chat ran on GPT-5.4 mini; breaker opened after 3 failures; end-to-end offline test

Also: prompt caching on Claude through the gateway (−56% on order-status chats, −85% on returns, same pass rate); per-turn model and reason in the console; a handoff bug found by the router runs (leaked tool markup) fixed with an automatic fallback handoff. `evals/baseline.json` is now the router run. 208 offline tests.

Key learnings:

- Keep one message format and convert at the edges; one OpenAI-format adapter covers GPT, Gemini and Sarvam through the gateway.
- Price per token is not price per chat: Gemini Flash cost nearly as much as Opus per case.
- Route with cheap rules, lean towards the strong model, and make it sticky.
- A cheaper model shows new failure modes (malformed tool calls): tools must give precise errors and a safe fallback.
- Warm caches between eval runs fake a big saving: compare costs on cold runs only.
- Fail over only before the shopper sees words, and only on "provider down" errors.

Stretch (not done yet): Sarvam 105B for Hindi-heavy sellers (streams tool calls; no full eval run yet).

## Phase 10

Status: **complete**. All 3 exit criteria pass. Notes: [docs/notes/phase-10.md](docs/notes/phase-10.md)

- [x] The same eval scenarios pass through both channels: web widget path 147/152 (97%), WhatsApp path 148/153 (97%), both passed the gate against the baseline (direct: 149/152)
- [x] A duplicate webhook never produces a duplicate reply: unique message ID + idempotent send keys; live 3 deliveries → 1 reply; crash-and-retry test sends nothing twice
- [x] A seller approves a return from WhatsApp: Approve/Reject buttons to approver numbers resume the Phase 5 workflow; the shopper is told at once (end-to-end test and every seller step in the WhatsApp eval run)

Also: one-script-tag widget (shadow DOM, streaming, photos, shopper-safe events, allowed origins), voice notes transcribed through the gateway, photos saved as return proof, 24-hour window with template fallback, out-for-delivery and COD-confirmation templates, console WhatsApp simulator, nightly CI smoke set through WhatsApp. WhatsApp runs in fake mode until `WHATSAPP_TOKEN` is set. 228 offline tests.

Key learnings:

- Everything on the internet can arrive twice: de-duplicate inbound, key every send.
- Acknowledge fast, work in a queue; leases and backoff make crashes and outages recoverable.
- Anything sent to a browser is public: filter events on the server.
- Text written for the model isn't text for the shopper; keep two versions.
- Run the whole eval suite through each channel: it caught a crash no unit test had.
- One odd reply isn't a bug until measured (Hinglish drift: 1 in 20+).

Stretch (not done yet): COD-to-prepaid nudges, NDR recovery, WhatsApp number as a verification factor.

## Phase 11

Status: **built; 2 of 3 exit criteria pass** (the third needs real pilot sellers). Notes: [docs/notes/phase-11.md](docs/notes/phase-11.md)

- [x] A new seller goes from sign-up to a working agent in under 10 minutes, timed: 30 s and 25 s of system time in two real-model runs (18/20 and 20/20 generated tests passed). A person's own time isn't measured yet; `/portal` has a timer for the first real seller
- [x] Tenant-isolation tests pass in CI: 18 tests (two sellers with identical order IDs and phones, a query auditor on every tenant query, portal 404s, per-seller memory, policies, WhatsApp routing, encrypted store tokens), a named CI step
- [ ] Pilot sellers reach 50%+ automated resolution on WISMO and returns: not started (needs 3–5 real sellers); the weekly report `python -m onboarding.pilot` is ready

Also: `TenantDB` tenant layer, per-seller unique indexes led by `seller_id`, seller keys (hashed), the 7-step `/portal` wizard with sandbox and go-live checklist, 20 auto-generated test questions grounded in the seller's own policies, per-seller monthly metering with 80%/100% alerts and a spend-cap handoff, Fernet-encrypted Shopify tokens, Dockerfile + compose (API + worker), `/healthz` and `/readyz`, a CI docker build job. 247 offline tests.

Key learnings:

- Make the safe way the only way: a tenant-scoped handle beats "remember to filter".
- Test isolation with identical IDs in two tenants, and audit every query: it found a real unscoped fetch.
- Return 404, not 403, for another tenant's IDs.
- A test generator is a model too: keep only facts found in the source text.
- One tenant's spending must not become everyone's problem: meter and cap per seller.
- Liveness must not depend on the database; readiness should.


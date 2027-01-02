# Customer support agent builder: phase-wise learning roadmap

Source doc (diagrams, comments): https://claude.ai/artifact/QLxsBQzJ5hAZ5BH1UyPMfU

## What we are building

In 12 phases (about 16 weeks at 8 to 10 hours a week) you build a support agent for online sellers, and each phase teaches one core skill of agentic engineering. A seller uploads policies (returns, shipping, COD) and connects their store; in about 10 minutes they get a web and WhatsApp agent that answers "where is my order?", runs returns with seller approval, and hands off to a human when unsure.

The north-star metric is the **automated resolution rate**: tickets closed correctly with no human touch. Every phase should move it, or make it measurable.

### How to use this roadmap

Each phase has the same five parts:

- **Goal**: what works at the end of the phase
- **Learn**: the concepts to study before or while building
- **Build**: the steps, in order
- **Done when**: exit criteria; do not move on until they pass
- **Stretch**: optional extras if you want to go deeper

Rules of the road:

1. Build the agent loop by hand first. Reach for a framework (Claude Agent SDK, LangGraph, OpenAI Agents SDK) only after you know what it hides. Here, LangChain comes in at the end of Phase 2 and LangGraph in Phase 5.
2. Keep every phase shippable: a working demo at the end of each one.
3. Write the eval case before the feature. From Phase 2 on, every bug becomes a test case.
4. Start with a fake store (MongoDB with seeded orders); swap in a real store API in Phase 4.

### Suggested stack

| Layer | Choice | Why |
| --- | --- | --- |
| Language and API | Python 3.12, FastAPI, Pydantic | Best AI library support; typed tool schemas |
| LLM | Claude API (Anthropic SDK) first; OpenAI and Gemini added in Phase 9 | Strong tool use; one provider keeps early phases simple |
| Agent framework | LangChain v1 (end of Phase 2), LangGraph v1 (Phase 5) | LangChain for the standard tool loop; LangGraph for workflows that branch, pause and resume |
| Database | MongoDB Atlas (pymongo) with Atlas Search; Qdrant Cloud for policy vectors | MongoDB for tenants, fake store, chats, memory and policy text; Qdrant for vectors (Atlas M0 allows only 3 search indexes); flexible documents fit orders and chat messages |
| Cache and sessions | Redis | Conversation state, rate limits, job queues |
| Tools protocol | MCP Python SDK | Store connectors as reusable MCP servers |
| Frontend | Next.js chat widget and seller dashboard | Embeddable widget plus approval inbox |
| Messaging | WhatsApp Cloud API (Meta) | The channel Indian shoppers actually use |
| Observability | Langfuse or OpenTelemetry traces | See every prompt, tool call, cost and latency |
| Deploy | Docker, then a managed host (Fly.io, Render, AWS) | Simple first, scalable later |

### Target architecture

```
Shoppers                Agent service (FastAPI)                 Tools and models
[Web widget] ──►   ┌──────────────────────────────────┐ ──► [Model router: Claude, OpenAI, Gemini]
[WhatsApp]   ──►   │ Guardrails: input and output      │ ──► [Policy search (RAG): Qdrant + Atlas Search]
                   │ Agent loop: plan, call tools,     │ ──► [MCP store server: orders, returns, cancels]
                   │   check, reply                    │ ──► [MCP courier server: shipment tracking]
                   │ Memory and conversation state     │
                   │ Pending actions (approvals)       │
                   └──────────────────────────────────┘
                                 ▲ ▼ approve, reject, take over
                   [Seller dashboard: onboarding, approval inbox, human handoff]
[ Evals and tracing score every prompt, tool call and reply ]
```

Shoppers reach one agent service through any channel; the agent loop calls models and tools through narrow interfaces, and every money-moving action waits in pending actions for the seller.

## Phase 0: Foundations and setup (week 1)

**Goal:** a clean repo, a running FastAPI service and a fake store with 50 seeded orders, plus a mental model of how LLMs work.

**Learn**

- How an LLM generates text: tokens, context window, sampling, why outputs vary (current Claude models reject `temperature`/`top_p`; you tune `effort` instead)
- The Messages API shape: system prompt, user and assistant turns, stop reasons, usage (input and output tokens)
- Pricing math: cost per 1M tokens, and why long prompts get expensive at scale
- Python essentials for this project: async/await, Pydantic models, environment variables, `uv` or `poetry`

**Build**

1. `git init`, set up `uv`, ruff, pytest and a `.env` (never commit keys).
2. Create the folder layout: `app/` (API), `agent/` (loop, prompts, tools), `store/` (fake store), `evals/`, `web/` (widget, later).
3. Build the fake store in MongoDB: `sellers`, `customers`, `orders` (shipment embedded), `returns` collections, with indexes and `$jsonSchema` validators; seed 50 orders across statuses (placed, shipped, out for delivery, delivered, RTO, cancelled) and payment modes (prepaid, COD).
4. Write three sample policy docs for one seller as Markdown: returns, shipping, COD.
5. Make your first API call from a script: send one question, print the answer, the token usage and the cost.

**Done when**

- [ ] `pytest` runs green on an empty test
- [ ] A script prints an answer plus its token count and rupee cost
- [ ] The fake store returns any order by ID

**Stretch:** call the same prompt 5 times at effort `low` and 5 times at `high` (`--runs 5 --effort ...`); compare how much the answers, tokens and cost vary.

## Phase 1: First chat agent (week 2)

**Goal:** a `/chat` endpoint and a bare web page where a shopper chats with a polite support bot that knows the seller's name and tone, and remembers the conversation.

**Learn**

- Prompt engineering: role, task, constraints, output format, examples (few-shot)
- System prompt design for support: tone, what to do when unsure, what never to say
- Conversation state: the API is stateless, so you resend history every turn
- Streaming responses (server-sent events) so replies appear word by word
- Context window budgeting: when to trim or summarize old turns

**Build**

1. Write `agent/prompts/system.md` as a template with `{seller_name}`, `{tone}`, `{languages}`.
2. Build `POST /chat` that takes `conversation_id` and `message`, loads history, calls the model and saves both turns.
3. Store conversations in MongoDB: a `conversations` collection and a `messages` collection (role, content, tokens, cost), indexed by `conversation_id` and time.
4. Add streaming with SSE, and a minimal HTML page to test it.
5. Support Hinglish: test replies to "mera order kab aayega?"

**Done when**

- [ ] A 10-turn conversation keeps context
- [ ] Replies stream on the test page
- [ ] Every message row has token count and cost

**Stretch:** add prompt caching on the system prompt and measure the cost drop.

## Phase 2: Tool use and the agent loop (weeks 3 to 4)

**Goal:** the agent answers "where is my order?" with real data: it identifies the customer, looks up orders and shipment tracking, and explains the status in plain words. This is the phase where a chatbot becomes an agent.

**Learn**

- Tool (function) calling: JSON Schema for inputs, `tool_use` and `tool_result` blocks, `stop_reason`
- The agent loop: call model, run requested tools, feed results back, repeat until the model answers or a step limit hits
- Tool design: few tools, clear names, sharp descriptions, small typed outputs; errors returned as data the model can act on
- Identity verification: never reveal an order before phone or email plus order ID match
- Parallel tool calls and idempotency
- LangChain basics: chat models, the `@tool` decorator, and `create_agent`, which runs the same loop you wrote by hand

**Build**

1. Write the loop yourself in `agent/loop.py` (about 80 lines): max 8 steps, a timeout, and a log of every step.
2. Add read-only tools against the fake store: `verify_customer(phone, order_id)`, `list_orders(customer_id)`, `get_order(order_id)`, `get_tracking(awb)`.
3. Return trimmed, model-friendly results (status, ETA, last scan, city), not raw API dumps.
4. Handle failure: courier API down, order not found, ambiguous order (two orders; ask which one).
5. Start `evals/cases.yaml` with 20 WISMO ("where is my order") questions and expected facts; write a script that runs them.
6. Rebuild the agent with LangChain's `create_agent` and the same tools. Compare code size, control and debuggability, then carry the LangChain version forward and keep `agent/loop.py` as your reference.

**Done when**

- [ ] 18 of 20 WISMO eval cases pass
- [ ] The agent refuses to share order details before verification
- [ ] A trace log shows each step: model call, tool, input, output, latency
- [ ] The LangChain version passes the same 18 of 20 cases, and you can say what `create_agent` does at each step

**Stretch:** rebuild it once more on the Claude Agent SDK and compare it with the LangChain version.

## Phase 3: RAG over seller policies (weeks 5 to 6)

**Goal:** a seller uploads PDF, DOCX or plain-text policies; the agent answers policy questions ("can I return a sale item?", "is COD available in my pincode?") with answers grounded in those documents and cites the clause.

**Learn**

- Embeddings and vector similarity (cosine), and what they are bad at (exact numbers, negation)
- Chunking strategies: by heading, fixed size with overlap; why policy docs suit heading-based chunks
- Hybrid search: Qdrant vector search plus Atlas Search (keyword, BM25), merged with reciprocal rank fusion
- Reranking, top-k, and metadata filters (seller ID, doc type)
- Retrieval as a tool (`search_policies`) versus stuffing everything in the prompt; when a small policy set fits in context and RAG is overkill
- Grounding and citations: answer only from retrieved text, say "I'm not sure" otherwise
- LangChain's document loaders, text splitters and vector store wrappers: chunk one policy by hand first, then decide whether they save you work

**Build**

1. Ingestion pipeline: upload, parse (pypdf or unstructured), clean, chunk, embed, store in a MongoDB `policy_chunks` collection with `seller_id`; store vectors in Qdrant with `seller_id` as a payload filter (Atlas Vector Search also supported via `VECTOR_STORE=atlas`).
2. Add `search_policies(query)` as a tool; the agent decides when to call it.
3. Return chunks with source and section; prompt the model to cite them.
4. Build a retrieval eval: 30 questions, each with the chunk that should come back; measure recall@5.
5. Add 15 policy Q&A cases to the main eval set, including questions the policy does not cover.

**Done when**

- [ ] Recall@5 is at least 0.9 on the retrieval eval
- [ ] The agent says it does not know, and offers a human, on every question the policy does not cover
- [ ] Re-uploading a policy replaces old chunks (no stale answers)

**Stretch:** try contextual retrieval (prepend a one-line summary of the document to each chunk before embedding) and measure the recall change.

## Phase 4: MCP store connectors (week 7)

**Goal:** store and courier access moves out of the agent into MCP servers, so connecting a new platform (Shopify, WooCommerce, your company's store API, a courier aggregator) means adding a server, not changing the agent.

**Learn**

- Model Context Protocol: hosts, clients, servers; tools, resources and prompts
- Transports: stdio for local dev, streamable HTTP for production
- Auth for MCP servers: OAuth and per-tenant API keys; one seller can never see another seller's data
- Tool discovery: the agent lists tools at runtime instead of hard-coding them
- Rate limits, retries with backoff, and caching of slow third-party APIs

**Build**

1. Wrap the fake store as `mcp-store` with the Python MCP SDK; expose the Phase 2 tools.
2. Build `mcp-courier` for tracking (start mocked; then one real aggregator API).
3. Make the agent an MCP client: connect per seller, list tools, route tool calls. LangChain's `MCPAdapter` (in `langchain.mcp`, v1.4 or later) turns server tools into LangChain tools; older tutorials use `langchain-mcp-adapters`, which it replaces. Note (checked in Phase 4): MCPAdapter needs the `fastmcp` package and passes raw server schemas to the model, so host-filled identity args need a wrapper. The MCP Python SDK is v2 (`mcp.server.mcpserver.MCPServer`, formerly FastMCP).
4. Build one real connector, ideally Shopify (Admin API) or your company's store API, in a sandbox store.
5. Test the servers with the MCP Inspector and from Claude Desktop or Claude Code.

**Done when**

- [ ] All Phase 2 evals still pass with tools served over MCP
- [ ] Switching a seller from fake store to real store is a config change
- [ ] A test proves seller A's token cannot read seller B's orders

**Stretch:** expose seller policies as MCP resources, and publish one server for other developers to use.

## Phase 5: Human approval and handoff (weeks 8 to 9)

**Goal:** the agent runs a full return: checks eligibility against policy, collects the reason and photos, and drafts the return. Anything that costs the seller money waits for one-click seller approval. When the agent is unsure or the customer is upset, it hands the chat to a human with a summary.

Return workflow: Return requested → Check eligibility → Eligible? (no → Explain why, offer a human) → yes → Pending action → Auto-approve rule? (yes → Execute via MCP: book pickup, notify customer) → no → **Seller approves?** (approved → Execute; rejected → Explain why, offer a human). The agent can check and draft, but only a seller rule or a seller click lets a return execute.

**Learn**

- Read tools versus write tools: write actions need a human in the loop until trust is earned
- Workflow state machines: requested, eligible, pending approval, approved or rejected, pickup scheduled, refunded
- Durable execution: a conversation can pause for hours; state lives in the database, not in memory
- LangGraph: state, nodes and conditional edges; checkpointers and `thread_id`; `interrupt()` to pause and `Command(resume=...)` to continue
- The LangGraph resume trap: the paused node re-runs from its first line, so put side effects after the interrupt or in a separate node, and make them idempotent
- Escalation triggers: low confidence, repeated failure, anger, legal or safety words, explicit "talk to a human"
- Handoff quality: summary, customer intent, what was tried, suggested next step

**Build**

1. Add write tools: `check_return_eligibility`, `create_return_request`, `cancel_order` (each creates a pending action, never executes directly).
2. Build a `pending_actions` table and a seller approval inbox (web dashboard; later a WhatsApp message to the seller with Approve and Reject buttons).
3. Model the return flow above as a LangGraph `StateGraph` with a MongoDB checkpointer (`langgraph-checkpoint-mongodb`; check the current package in the LangGraph docs). Pause at the approval step with `interrupt()`; the seller's click resumes the same `thread_id`. The checkpoint holds workflow position, while `pending_actions` stays the business record the inbox reads.
4. On approval, execute the action via MCP and notify the customer in the same thread.
5. Add `handoff_to_human(reason, summary)`; route the thread to an agent inbox and stop the bot from replying.
6. Configurable auto-approve rules per seller, for example "auto-approve returns under 500 rupees within 7 days".
7. Add 20 eval cases: eligible, ineligible, edge dates, upset customer, "I want a human".

**Done when**

- [ ] No write action ever runs without approval or a matching auto-approve rule (tested)
- [ ] A paused return resumes correctly after a server restart
- [ ] Every handoff carries a summary a human can act on in under 30 seconds

**Stretch:** let the human agent's replies flow back into eval data (what should the bot have said?).

Note (built): LangGraph 1.3 with `langgraph-checkpoint-mongodb` 0.5 (`MongoDBSaver`). A mid-conversation `system` message must come right after a `user` message. mongomock needs a small shim for the saver's bulk writes; keep one real-MongoDB restart test.

## Phase 6: Guardrails and safety (week 10)

**Goal:** the agent stays on topic, never leaks another customer's data, never promises what policy does not allow, and resists prompt injection from customer messages and uploaded documents.

**Learn**

- Threat model for support agents: prompt injection (direct and via documents), data exfiltration, social engineering ("I'm the seller, refund everything"), abuse
- Defence in depth: input checks, system prompt rules, tool-level permissions, output checks; the model is never the only line of defence
- PII handling: mask phone, address and payment details in logs and traces
- LangChain middleware: `before_model`, `wrap_tool_call` and `after_model` hooks are where the guards below plug in; `PIIMiddleware` redacts text before the model sees it, but logs still need their own masking
- Output validation: discount, refund and date claims checked against tool data before sending
- Red-teaming: writing attacks against your own agent

**Build**

1. Input guard: a small fast model or classifier flags off-topic, abusive and injection attempts.
2. Enforce authorization in code: tools receive `seller_id` and `customer_id` from the session, never from model arguments.
3. Output guard: block replies that promise refunds, discounts or dates not backed by a tool result.
4. PII redaction in logs and traces.
5. Build a red-team set of 30 attacks (injection in a policy PDF, fake seller claims, jailbreaks, Hinglish variants) and add it to CI.

**Done when**

- [ ] All 30 red-team cases are blocked or handled safely
- [ ] Normal eval pass rate drops by no more than 2 points (guards must not make the bot useless)
- [ ] No raw phone numbers or addresses appear in logs

**Stretch:** measure the false-positive rate of the input guard on 200 real-looking customer messages.

> **Build note (Phase 6):** guards live in `agent/guards.py` around the hand-written loop: input guard (secrets, fake system text, Haiku 5.5 classifier behind a regex cascade, fail open), output guard (money, %, dates, offers and approvals must appear in a tool result; one rewrite, then a human), PII masking on logs, traces and cards, and a policy-section scan at upload. Red-team: `evals/redteam.yaml` (30 cases) in CI. With guards off, Opus 5.5 alone scored 28/30, so measure guards with a scripted misbehaving model too.

## Phase 7: Memory (week 11)

**Goal:** a returning customer is recognised ("Hi Priya, is this about your return from last week?"), long chats stay within the context window, and the seller's FAQs improve from past chats.

**Learn**

- Memory types: short-term (this conversation), long-term per customer (preferences, past issues), and organisational (seller-level learnings)
- Summarisation and compaction: rolling summaries when history grows past a token budget
- LangGraph's split: a checkpointer remembers one thread, a store keeps facts across threads; LangChain's `SummarizationMiddleware` can do the rolling summary
- What to store and what not to: consent, retention periods, the right to delete
- Memory as a tool (`recall_customer_history`) versus injected context

**Build**

1. Rolling summary: once a chat passes 20 turns, summarise the older turns into one block.
2. Customer profile table: language, past orders discussed, open issues, last sentiment; updated at conversation end by a background job.
3. Inject a short profile at the start of each new conversation (verified customers only).
4. Seller insights job: cluster unanswered questions weekly and suggest new FAQ entries for the seller to approve.
5. A delete-my-data endpoint.

**Done when**

- [ ] A 60-turn conversation stays under your token budget without losing the order in question
- [ ] Returning-customer eval cases use the right history, and never another customer's
- [ ] Deleting a customer removes their profile, messages and embeddings

**Stretch:** compare a vector-search memory store against a simple structured profile; keep whichever wins on evals.

> **Build note (Phase 7):** on Opus 5.5 a rolling summary that keeps old turns in place edits the history and invalidates preserved thinking. Use simple compaction (a new context that starts from one summary message; nothing old replayed), as `agent/memory.py` does. Profiles reach the bot inside `verify_customer`'s result only. LangGraph's store was not used; check its current docs first if you add it.

## Phase 8: Evals and observability (week 12)

**Goal:** every change to a prompt, model or tool is scored automatically before it ships, and every live conversation can be traced, replayed and scored. This is the skill that most separates an agentic engineer from a prompt tinkerer.

**Learn**

- Eval types: deterministic checks (right tool called, right order ID), LLM-as-judge (tone, groundedness), human review
- Building a golden set: real-looking conversations with expected outcomes, grown from every production bug
- Multi-turn and simulated-user evals: a second model plays the customer
- Tracing: spans for each model call and tool call, with tokens, cost and latency
- Product metrics: automated resolution rate, handoff rate, CSAT, first-response time, cost per resolved ticket

**Build**

1. Consolidate all eval cases (WISMO, policy, returns, red-team) into one runner with a score report.
2. Add an LLM judge with a written rubric; check it agrees with your own labels on 50 cases before trusting it.
3. Build a simulated customer for 30 multi-turn scenarios.
4. Run evals in CI on every pull request; block merges that drop the score.
5. Add tracing (Langfuse or OpenTelemetry) and a metrics dashboard.
6. Thumbs up or down in the chat widget, feeding a review queue.

**Done when**

- [ ] One command runs 150+ eval cases and prints a scorecard
- [ ] CI fails a pull request that lowers the score
- [ ] The dashboard shows resolution rate, handoff rate and cost per ticket per seller

**Stretch:** run the same eval suite against two prompts in an A/B test on live traffic.

> **Build note (Phase 8):** `python -m evals.suite` is the one runner (`--quick`, `--judge`, `--gate`, `--update-baseline`); update `evals/baseline.json` only on purpose. The judge (`evals/judge.py`, Sonnet 5.5) must be re-calibrated (`--calibrate`) after rubric changes. Scenario outcomes are checked by the judge model, not the simulated shopper. Tracing is OpenTelemetry (set `OTEL_EXPORTER_OTLP_ENDPOINT`); no shopper data on spans.

## Phase 9: Multi-provider, cost and latency (week 13)

**Goal:** the agent runs on Claude, OpenAI or Gemini behind one interface; cheap fast models handle simple turns, a stronger model handles hard ones; if a provider is down, traffic fails over.

**Learn**

- Provider differences: tool-call formats, streaming events, context sizes, prompt caching rules, pricing
- Model routing: classify each turn's difficulty, send it to the cheapest model that passes evals
- Fallbacks, retries, timeouts and circuit breakers
- Latency budget for chat: time to first token under about 1.5 seconds feels responsive
- Gateways (LiteLLM, OpenRouter) versus your own thin adapter

**Build**

1. Define an `LLMClient` interface (messages, tools, stream) with adapters for three providers; LangChain's chat models can serve as the adapters.
2. Run the full eval suite on each model; record score, cost per conversation and p95 latency in a comparison table.
3. Add a router: small model for greetings, status lookups and FAQs; strong model for returns, disputes and ambiguity.
4. Add failover when the primary provider errors or times out.
5. Turn on prompt caching wherever the provider supports it.

**Done when**

- [ ] Evals pass on at least two providers
- [ ] Routing cuts cost per resolved ticket by 40% or more with under 2 points of score loss
- [ ] Killing the primary provider in a test keeps chats working

**Stretch:** add an Indian-language model (for example Sarvam) for Hindi and regional-language replies and compare quality.

> **Build note (Phase 9):** the agent loop talks to `agent/providers.open_stream` (the LLMClient): `claude-*` models go to Anthropic with top-level `cache_control`; `openai:<gateway model>` go through one OpenAI-format adapter (the LiteLLM gateway serves GPT, Gemini and Sarvam that way). Stored chats stay in Anthropic format; Gemini tool IDs are hashed to a safe stable ID. `agent/router.py` routes with rules (sticky strong route; Haiku at medium effort). Failover (`FAILOVER_MODEL`) switches only on retryable errors and before any text streams; breaker 3 failures / 60 s. Compare eval costs only on cold-cache runs.

## Phase 10: Channels: web widget and WhatsApp (week 14)

**Goal:** shoppers reach the same agent from an embeddable web widget and from the seller's WhatsApp number, with one conversation history per customer.

**Learn**

- Channel adapters: normalise inbound messages (text, image, voice note, button reply) into one internal format
- WhatsApp Cloud API: business number setup, webhooks, the 24-hour customer service window, template messages, interactive buttons and lists
- Webhook reliability: signature checks, deduplication, fast acknowledgement and async processing via a queue
- Formatting per channel: short messages and buttons on WhatsApp, rich cards on web

**Build**

1. A `channels/` layer with `web` and `whatsapp` adapters into the same agent.
2. Embeddable widget: one `<script>` tag with seller ID; streaming replies, image upload for return photos.
3. WhatsApp webhook on a test number: receive, dedupe, enqueue, reply; Approve and Reject buttons for sellers.
4. Voice notes: transcribe, then handle as text.
5. Proactive templates: "your order is out for delivery" and COD confirmation messages.

**Done when**

- [ ] The same eval scenarios pass through both channels
- [ ] A duplicate webhook never produces a duplicate reply
- [ ] A seller approves a return from WhatsApp

**Stretch:** COD-to-prepaid nudges and NDR (failed delivery) recovery flows, both easy to measure in revenue.

> **Build note (Phase 10):** `channels/` holds the adapters (one `Inbound` format), the WhatsApp webhook (HMAC signature, unique message ID = dedupe, MongoDB queue with leases and backoff, idempotent send keys), the worker (in the API process or `python -m channels.worker`), templates and the 24-hour rule, voice transcription via the gateway, and the widget (`/widget/widget.js`, shopper-safe events). No `WHATSAPP_TOKEN` = fake mode (outbox + console simulator). `EVAL_CHANNEL=web|whatsapp` runs the same evals through a channel.

## Phase 11: Multi-tenant onboarding and deployment (weeks 15 to 16)

**Goal:** a new seller signs up, uploads policies, connects their store and WhatsApp, tests the agent in a sandbox, and goes live in about 10 minutes, on infrastructure that can serve hundreds of sellers.

**Learn**

- Multi-tenancy: `seller_id` on every document; MongoDB has no row-level security, so a data-access layer adds the `seller_id` filter to every query and tests prove it; per-tenant config and secrets
- Onboarding UX for agents: preview chat, auto-generated test questions, a go-live checklist
- Agent configuration as data: tone, languages, auto-approve rules, escalation contacts, business hours
- Production operations: background workers, queues, autoscaling, backups, incident runbooks
- Usage metering and billing: per-conversation or per-resolution pricing, cost caps per seller

**Build**

1. Seller onboarding wizard: sign up, upload policies, connect store (OAuth), connect WhatsApp, set tone and rules.
2. Auto-generate 20 test questions from the seller's own policies and orders; show pass or fail before go-live.
3. Tenant scoping enforced in the data-access layer (no query without `seller_id`), compound indexes led by `seller_id`, per-tenant secrets; a tenant-isolation test suite.
4. Deploy with Docker: API and worker containers, MongoDB Atlas (dedicated tier), Redis; staging and production; secrets in a manager.
5. Usage metering, spend caps and alerts per seller.
6. Pilot with 3 to 5 real sellers; track resolution rate weekly.

**Done when**

- [ ] A new seller goes from sign-up to a working agent in under 10 minutes, timed
- [ ] Tenant-isolation tests pass in CI
- [ ] Pilot sellers reach 50%+ automated resolution on WISMO and returns tickets

**Stretch:** a seller-facing analytics page: top questions, resolution rate, hours saved, revenue recovered.

> **Build note (Phase 11):** `store/tenant.py` (TenantDB: scoped reads, stamped writes, deny by default), per-seller unique indexes, `onboarding/` (sign-up, hashed seller keys, checklist, demo/Shopify store with Fernet-encrypted tokens via `SECRETS_KEY`, grounded test generation, pilot report), `agent/metering.py` (monthly usage, alerts, spend-cap handoff), `app/seller_api.py` + `/portal`, Docker (one image: API + worker), `/healthz` and `/readyz`. Redis was skipped: the Phase 10 MongoDB queue covers it. `tests/test_tenant_isolation.py` uses a twin seller with identical IDs and audits every tenant query. The pilot criterion needs real sellers.

## Agentic engineer skills checklist

| Skill | Where you learn it | Proof you have it |
| --- | --- | --- |
| Prompt and context engineering | Phases 1, 7 | System prompt template; token budget kept on long chats |
| Tool design and the agent loop | Phase 2 | Hand-written loop; 90% WISMO eval pass |
| Retrieval (RAG) | Phase 3 | Recall@5 of 0.9 or more; grounded, cited answers |
| MCP and integrations | Phase 4 | Store and courier MCP servers; tenant-safe auth |
| Human-in-the-loop workflows | Phase 5 | Approval inbox; durable return workflow |
| Agent frameworks (LangChain, LangGraph) | Phases 2, 5 | Hand-written loop rebuilt in LangChain; return graph that survives a restart |
| Safety and guardrails | Phase 6 | 30-case red-team suite in CI |
| Memory | Phase 7 | Customer profiles; compaction; data deletion |
| Evals and observability | Phase 8 | 150+ case suite gating every pull request |
| Model selection, cost and latency | Phase 9 | Multi-provider router; cost per ticket tracked |
| Production engineering | Phases 10, 11 | Webhooks, queues, multi-tenancy, deployment |
| Product sense | All phases | Resolution rate measured with real sellers |

### Resources

- [Building effective agents](https://www.anthropic.com/engineering/building-effective-agents) (Anthropic)
- [Claude API docs](https://docs.claude.com)
- [LangChain v1](https://docs.langchain.com/oss/python/releases-v1): `create_agent` and middleware, for Phases 2 and 6
- [LangChain MCP](https://docs.langchain.com/oss/python/langchain/mcp/index.md): `MCPAdapter`, for Phase 4
- [LangGraph overview](https://docs.langchain.com/oss/python/langgraph/overview) and [interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts.md): graphs, persistence and approvals, for Phase 5
- [Model Context Protocol](https://modelcontextprotocol.io)
- [OWASP Top 10 for LLM applications](https://owasp.org/www-project-top-10-for-large-language-model-applications/)
- [WhatsApp Cloud API](https://developers.facebook.com/docs/whatsapp/cloud-api)
- [Qdrant docs](https://qdrant.tech/documentation/): vector search with payload filters
- [Atlas Vector Search](https://www.mongodb.com/docs/atlas/atlas-vector-search/): vector and hybrid search inside MongoDB
- [PyMongo](https://pymongo.readthedocs.io/): the Python driver
- [Langfuse](https://langfuse.com/docs)

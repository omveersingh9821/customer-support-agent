# Phase 7 (detailed): memory

Simple version: [../phase-7.md](../phase-7.md).

## What was built

| Piece | File | What it does |
| --- | --- | --- |
| Memory module | `agent/memory.py` | Compaction, profiles, profile brief, policy gaps, insights, FAQ decisions, delete-my-data, CLI jobs |
| Chat integration | `agent/chat.py` | `needs_compaction` → `compact` at the start of a turn (`compacted` event); history = `memory.model_rows` (current epoch); `build_messages` opens the first user message of an epoch with the summary; `log_policy_gap` after each saved turn |
| Rows carry an epoch | `store/chats.py` | `append_rows` stamps `epoch` from the conversation |
| Verification | `agent/tools.py` | Records the proved order ID and every `order_id` in trusted results (`known_values.order_id`); adds `returning_customer` to a successful `verify_customer` |
| Prompt | `agent/prompts/system.md` | Two paragraphs: long chats (summary) and returning shoppers |
| API | `app/main.py` | `POST /api/conversations/{id}/end`, `POST /api/jobs/profiles`, `GET /api/sellers/{s}/customers/{c}/profile`, `POST /api/sellers/{s}/customers/{c}/delete`, `GET /api/sellers/{s}/faq`, `POST /api/sellers/{s}/insights`, `POST /api/faq/{id}/decide`; reseed drops the memory collections |
| Console | `web/console/index.html` | "New context" divider with the summary, **End chat**, customer memory + delete button, FAQ suggestions in the inbox |
| Evals | `evals/cases.yaml`, `evals/run.py`, `evals/long_chat.py` | 5 `mem-*` cases with `{end_chat}` / `{new_chat}` steps; the live 60-turn run |
| Tests | `tests/test_memory.py` | 12 tests; the small model is faked |

## 1. Compaction on a model with preserved thinking

Opus 5.5 thinking blocks are bound to the exact prefix (system, tools, every earlier message). The migration guide lists the safe shapes; for client-side compaction it recommends **simple compaction**: "summarize it into a single message, start the next request with that summary plus the new user turn, and replay nothing else". A rolling summary that keeps a verbatim tail *in place* is an edit of earlier turns (that shape exists only under a newer compaction beta we don't use through the gateway).

Implementation:

- `conversations.epoch` (starts at 0), `compacted_at_turn`, `compactions`.
- Trigger at the start of a turn: `turns - compacted_at_turn >= MEMORY_COMPACT_TURNS` (20) or `last_context_tokens > MEMORY_COMPACT_TOKENS` (20,000); never with fewer than 2 turns in the context.
- `compact()` renders the current epoch as plain text (`transcript`: shopper lines, bot text blocks, tool calls, tool results cut to 400 chars, system notes), asks `claude-haiku-5-5` (effort low, JSON schema `{summary, current_order_id}`) for at most 180 words, then appends a `summary` row in the **new** epoch: the summary, "Order being discussed: …", and the last 3 exchanges word for word.
- `build_messages` turns the epoch's rows into API messages. The `summary` row is not a message of its own (the first message must be a user message); it becomes the first text block of the next user message: `[{"type":"text","text": summary}, {"type":"text","text": message}]`. Built the same way every turn, so the bytes are identical and history stays append-only inside the epoch (tested).
- `last_context_tokens` is reset to 0 so the context-budget handoff doesn't fire on the old number.
- Tool-round safety: compaction only runs between turns, never while a `tool_use` waits for its result.
- Facts that must survive live outside the chat: `verified_customer_id`, `verify_failures`, `known_values` (awb and order IDs) on the conversation; requests in `pending_actions`.

## 2. Profiles

`update_profile(db, conversation_id)`:

- Verified chats only; otherwise just marks `profiled_turn`.
- Haiku fills `{language: english|hinglish|hindi|other, issue (≤ 20 words), resolved, sentiment: happy|neutral|frustrated|angry}` from the transcript (last 12,000 chars, tool results cut to 200).
- `orders` = `known_values.order_id` (from our tool results and the verified order), never model text.
- Upsert on `(seller_id, customer_id)` (unique index): `$set` language, sentiment, `last_contact`, `expires_at = last_contact + 180 days` (TTL index, `expireAfterSeconds: 0`); `$addToSet` orders; `$push` history with `$slice: -5`; `$inc` conversations.

`run_profile_job(idle_minutes=30)`: verified conversations with `updated_at` older than the cutoff and `profiled_turn < turns`. Runs by CLI (`python -m agent.memory profiles`), by API, or the console's **End chat**.

`profile_brief(seller, customer)`: open requests read live from `pending_actions` (status not final), plus chats before, last contact (relative to the store's today), language, last issue and whether it was resolved, last mood, last 5 order IDs, and a `how_to_use` line. Returned only inside a successful `verify_customer` result.

Injected vs tool: the brief rides on an existing tool result, so no extra model step and no way to ask for it before verification. A `recall_customer_history` tool would suit large or rarely-needed memory.

## 3. Seller insights

- `log_policy_gap`: after a saved turn, if `search_policies` ran in that turn and the reply matches `NOT_SURE` (English and Hinglish "not sure / couldn't find / connect you with our team / pata nahi"), store the masked question with seller, conversation and customer.
- `run_insights(seller, threshold=0.6, min_count=2)`: embed unclustered questions (`text-embedding-3-small` via the gateway; vectors stored on the gap, so deletion removes them), greedy clustering by cosine to a running centroid, Haiku names each cluster with ≥ 2 questions, store `faq_suggestions` (pending). Smaller groups wait for more questions.
- `decide_faq`: approve requires the seller's answer; all approved FAQs are rendered to `faq.md` and ingested with the normal RAG pipeline (versioned replace from Phase 3, injection scan from Phase 6).

Live run: 5 unanswerable questions → 2 suggestions ("Do you ship orders to Nepal?" ×3, "Do you offer gift wrapping for orders?" ×2), 0 left waiting; after approval the bot answered "Can you send my order to Pokhara in Nepal?" from the FAQ with a citation.

## 4. Delete my data

`delete_customer_data(seller, customer, phone=None)`:

- Conversations: verified as this customer, plus (if a phone is given) any chat with a user message containing those 10 digits with optional spaces or dashes.
- Deletes by conversation: messages, traces, chat_photos, store_updates, handoffs, conversations.
- Deletes by customer: pending_actions, their workflow checkpoints and writes (by `thread_id` = action ID), customer_profiles, policy_gaps (with embeddings).
- FAQ suggestions: their examples are removed; a pending suggestion with no examples left is deleted. Approved FAQ text (the seller's own words) stays.
- Receipt in `deletion_log`: seller, `sha256(seller:customer)[:16]`, time, counts.
- Not touched: the seller's store (orders, customers): the seller's own records and legal obligations. Qdrant holds only policy vectors, no customer data.

## Results

| Check | Result | Cost |
| --- | --- | --- |
| Memory evals (`mem-*`) | **5 / 5** | ₹65.45 |
| Live 60-turn chat | All 5 checks pass; peak 21,002 / 30,000 tokens; new contexts at turns 21, 40, 59 | ₹442.22 + ₹0.23 summaries |
| Live insights loop | 2 suggestions, FAQ answered | ≈ ₹15 |
| Offline tests | 171 pass | |

| Full suite after the prompt change | 60 / 61, then 61 / 61 after fixing the grader (`ret-auto-small`: "pick them up" didn't match "pickup"; the bot was right) | ₹434 + ₹148 reruns |
| Red-team after the prompt change | 30 / 30 | ₹114 |

Token growth per context: 5.6k → 12.2k over turns 1 to 19 (policy answers), 7.0k → 19.1k over turns 22 to 37, 6.8k → 20.8k over turns 40 to 58. Without compaction, extrapolated, the 30k budget is crossed around turn 45.

## Stretch and open items

- Compare a vector memory store (past chat snippets, searched by similarity) with the structured profile on the `mem-*` evals.
- A lower compaction threshold (12k tokens) or prompt caching (Phase 9) to cut long-chat cost.
- LangGraph's split (checkpointer = one thread, store = across threads) maps to our `conversations`/`messages` versus `customer_profiles`; we did not add a LangGraph store. Check the current LangGraph docs before doing so.
- Consent: a seller-level switch to turn profiles off, and a shopper-facing "don't remember me" message that triggers the delete flow.

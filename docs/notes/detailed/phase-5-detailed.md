# Phase 5 (detailed): human approval, durable workflows and handoff

Simple version: [../phase-5.md](../phase-5.md).

## What was built

| File | Purpose |
| --- | --- |
| `agent/returns.py` | Return and cancellation rules as code: `check_return()`, `matching_rule()`, per-seller `return_rules` and `approval_rules` with defaults |
| `agent/workflow.py` | The approval workflow: `pending_actions` records, the LangGraph `StateGraph`, `start()`, `decide_action()`, `is_paused()` |
| `agent/actions.py` | The five model-facing Phase 5 tools (host-side): `check_return_eligibility`, `request_return`, `request_cancellation`, `get_request_status`, `handoff_to_human` |
| `agent/handoff.py` | Handoff cards, validation (60/100 words), automatic handoffs, resolve, `LEGAL_WORDS` |
| `agent/tools.py` | Internal and write tools hidden from the model; `call_internal()` is the only path to a write and checks the approved action |
| `agent/chat.py` | Store updates as a system message after the user message; bot silent during a handoff; code backstops (legal words, verification lock, loop failure, context budget) |
| `connectors/store_server.py` | New tools: `get_order_facts`, `list_returns` (internal), `create_return`, `cancel_order` (write, idempotency key) |
| `connectors/fake_store.py` | Idempotent `create_return` / `cancel_order` on the fake store; Shopify backend raises `NotImplementedError` for writes (fails safe to a human) |
| `store/chats.py` | `append_rows`, `append_thread`; row kinds `store_update` (role system) and `human_thread` (role thread, not sent to the model) |
| `app/main.py` | `/api/actions`, `/api/actions/{id}/decide`, `/api/sellers/{id}/rules`, `/api/handoffs`, reply and resolve, `/api/chat/{id}/updates`, `/api/chat/{id}/photos` |
| `web/console/index.html` | Seller inbox tab; photo button; store notices, agent bubbles and handoff bar in the chat (polled every 4 s) |
| `tests/test_workflow.py` | 22 tests: rules, write guard, every-path write audit, idempotency, resume, store updates, handoff |
| `tests/test_restart.py` + `tests/restart_helper.py` | Two-process restart test on a real MongoDB (integration) |
| `evals/cases.yaml`, `evals/run.py` | 21 Phase 5 cases; steps between turns; state grading (`actions`, `no_action_for`, `handoff`, `card_mentions`, `last_with_human`, `tools_any`) |

New collections: `pending_actions`, `store_updates`, `handoffs`, `chat_photos`, `workflow_checkpoints`, `workflow_checkpoint_writes`. The re-seed endpoint drops them.

## Library versions checked before writing code

- `langgraph` 1.3.6, `langgraph-checkpoint-mongodb` 0.5.1: `MongoDBSaver(client, db_name, checkpoint_collection_name, writes_collection_name)`, `interrupt()`, `Command(resume=...)`, `StateGraph(State, context_schema=Ctx)`, `invoke(..., context=Ctx(db))`, nodes take `runtime: Runtime[Ctx]`.
- Probe results: on resume the paused node re-ran from its first line (counter went 1 → 2) and `interrupt()` returned the resume value; a second resume on a finished thread did nothing (no re-execution).
- Mid-conversation `{"role": "system"}` messages on Opus 5.5 through the LiteLLM gateway: rejected after an assistant message ("role 'system' must follow a 'user' message…"), accepted right after a user message.

## Design decisions

1. **Model-facing tools are host-side, writes are server-side.** `request_return` is about the conversation and the workflow, so it lives in the host; `create_return` is about the store platform, so it lives in the store server. The host policy (`_meta["support/policy"]`) gains `visibility: internal` and `write: true`.
2. **The write gate re-reads the database.** `call_internal(..., approved_action=...)` loads the action by ID and requires `status == "approved"` plus matching `seller_id`, `customer_id` and `order_id`. A caller passing a dict with `"status": "approved"` is refused (tested).
3. **Rules in code, re-checked at submit time.** `request_return` runs `check_return()` again instead of trusting the model's earlier call.
4. **Two records.** `pending_actions` is the business record with a `history` array; the checkpoint is workflow position. `thread_id = action_id`.
5. **Resume-safe nodes.** No side effects before `interrupt()`; `set_status(..., expect=[...])` is a conditional `update_one`; writes carry `idempotency_key = action_id`; `store_updates` uses an upsert on `(action_id, event)`.
6. **Auto-approval runs in the same graph.** `decide` sets `approved` with `rule` and `decided_by = "rule:<name>"`; `await_seller` returns without interrupting. One code path for both.
7. **Notifications.** A store update is shown to the shopper at once (polled notice, like a WhatsApp template message) and given to the model once, as a system message after the next user message, saved as a `store_update` row so history stays append-only. Updates produced inside the same turn (auto-approved) are marked `shown_in_reply` and `delivered`, since the tool result already told the model.
8. **Handoff stops the model.** With an open handoff, shopper messages are stored as `human_thread` rows and no model call happens. On resolve, the human thread reaches the model in the next system note.
9. **Card budget.** Summary ≤ 60 words, card ≤ 100 words (≈ 30 s at 200 wpm). Model cards failing the check return `card_too_long` to the model. System cards are built from state without a model call.
10. **Photos.** Counted from `chat_photos` for the conversation (images ≤ 2 MB, max 5), never from the model's claim.

## Default rules (Desi Threads)

```python
DEFAULT_RETURN_RULES = {
    "window_days": 7,
    "damaged_report_days": 2,
    "photos_needed_for_damage": 3,
    "non_returnable_categories": ["innerwear"],
    "sale_items_exchange_only": True,
    "confirm_categories": {"jewellery": "the seal is unbroken and the tag is attached"},
}
DEFAULT_APPROVAL_RULES = [
    {"name": "small_return", "action": "return", "max_amount_inr": 500},
    {
        "name": "unpaid_cod_cancel",
        "action": "cancel",
        "statuses": ["placed"],
        "payment_modes": ["cod"],
    },
]
```

A return with an unknown category (some platforms) never matches an auto rule.

## Verification

- Offline: 122 tests (22 new in `test_workflow.py`, plus updated tool-list tests).
- Restart: `tests/test_restart.py` on a temporary local MongoDB 8.0 (`MONGODB_TEST_URI=mongodb://127.0.0.1:27099`) with validators on. Process 1 seeds, verifies, files the ORD-1026 return, pauses and exits; process 2 approves; the return exists, the checkpoint is no longer paused, the store update targets the right chat. Atlas still refused this machine's IP, so it was not run there.
- Evals: first full run 53/56; after three fixes, final full run **56/56** (₹352.04, ₹6.29 per case). Earlier cases cost ₹7.35 to ₹7.5 per order lookup now against ₹3.2 in Phase 4: the five new tool definitions and the longer prompt add about 2,500 input tokens to every model call. Prompt caching (the open Phase 1 stretch) is now the biggest saving available.
- Live run (port 8011, memory store): return filed → inbox shows it paused → approve → chat notice → "any update?" relays pickup date (₹2.19) → handoff card 83 words → bot silent.

## Eval failures found and fixed

| Case | Symptom | Cause | Fix |
| --- | --- | --- | --- |
| ret-out-of-window, ret-already-requested | Asked for reason and refund/exchange instead of refusing | Required `reason_type`/`resolution` in the check tool | Optional; blockers first; `needs` and `rules_that_apply` |
| ret-needs-seller, -approves, -rejects | Bot asked whether "wrong size" meant wrong item | Ambiguous case wording | "too small for our bed" |
| ret-seller-rejects | "turned down" not accepted | Narrow word list | Widened |
| ret-innerwear (after the fix) | Passed no reason, then skipped the hygiene note | Optional args invited omission | Prompt: pass known details; `eligible_only_if` field |
| policy-damaged | Verified instead of explaining the 48-hour rule | New return flow took over | Prompt step 0: explain, then offer |
| policy-plus-order | Used the rules tool, not the document | Expected tool list predates Phase 5 | `tools_any: [[search_policies, check_return_eligibility]]` |

## Known gaps

- No seller authentication on the inbox (Phase 11); WhatsApp approve/reject buttons come with the WhatsApp channel.
- Shopify writes are not implemented (`returnRequest` / `returnCreate`, `write_returns` scope); they fail safe into a handoff.
- Return IDs in the fake store use a count (fine for a demo, racy in production).
- A failed write after approval goes to a human; there is no automatic retry with backoff yet.

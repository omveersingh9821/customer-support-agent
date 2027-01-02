# Phase 10 (detailed): channels, web widget and WhatsApp

Simple version: [../phase-10.md](../phase-10.md).

## Exit criteria

| Criterion | Result |
| --- | --- |
| The same eval scenarios pass through both channels | `EVAL_CHANNEL=web`: 147/152 (97%), ₹315, gate passed. `EVAL_CHANNEL=whatsapp`: 148/153 (97%; 147/152 on the baseline's cases), gate passed. Direct baseline: 149/152. The misses are the same Haiku-routed general policy questions in every mode (`pol-address-after-dispatch`, `pol-courier-change`, `pol-prepaid-rto-refund`) plus single judge findings |
| A duplicate webhook never produces a duplicate reply | `test_a_duplicate_webhook_never_produces_a_duplicate_reply` (3 deliveries → 1 queued, 2 duplicates, 1 model call, 1 reply), `test_a_crashed_job_is_retried_without_sending_twice`. Live on port 8011: 3 signed POSTs → `queued 1`, `duplicates 1`, `duplicates 1`, one reply; each answered in ~1 ms. The WhatsApp eval harness delivers every message twice |
| A seller approves a return from WhatsApp | `test_a_seller_approves_a_return_from_whatsapp` end to end; every `seller:` step in the WhatsApp eval run went through the approver's button (`harness.seller_decides`) |

## Files

| File | What it does |
| --- | --- |
| `channels/base.py` | `Inbound` (the internal message format), `to_whatsapp_markup`, `split_message` (4096 limit), `digits` |
| `channels/sessions.py` | (seller, channel, user) → conversation; new chat after 24 h of silence; `in_window` for the 24-hour rule |
| `channels/whatsapp.py` | Signature (HMAC-SHA256 over raw bytes, constant-time compare), `parse` (text, image, audio, interactive button, template quick reply; statuses skipped), `handle_webhook` (check → unique insert → queue), `WhatsAppClient` (text, buttons, template, media; fake mode writes to `wa_outbox`), `shown_text` |
| `channels/worker.py` | Claim with lease, retries with backoff, burst merging, voice/image handling, COD buttons, seller commands, idempotent sends, `run_forever` / background thread |
| `channels/notify.py` | Approval card with Approve/Reject to approver numbers; `shopper_text` (shopper-facing update wording); `push_updates` (store updates and human replies to WhatsApp, template outside the window) |
| `channels/templates.py` | Template registry (`order_out_for_delivery`, `cod_confirmation` with quick replies, `order_update`), proactive senders |
| `channels/voice.py` | Transcription via the gateway (`gpt-4o-transcribe`, with an ORD-ID prompt hint) |
| `channels/web.py` | Widget checks (seller, session ID format, allowed origins), shopper-safe event filter, history |
| `channels/harness.py` | `EVAL_CHANNEL=direct|web|whatsapp` for the eval runners |
| `app/channels_api.py` | `/webhooks/whatsapp` (GET verify, POST), `/api/whatsapp/simulate|process|outbox`, proactive sends, the widget sub-app at `/widget` (own CORS) |
| `web/widget/widget.js`, `demo.html` | The embeddable widget (shadow DOM, SSE over fetch, photo upload, history polling) and a demo shop page |
| `web/console/index.html` | WhatsApp tab: shopper and seller phones, duplicate delivery, voice recording, photo, templates |
| `agent/workflow.py` | On `pending_approval`, calls `notify.approval_needed` |
| `agent/chat.py`, `store/chats.py` | Conversations carry their channel; `save_photo` shared by the console, widget and WhatsApp |
| `tests/test_channels.py` | 20 offline tests |

## WhatsApp Cloud API facts used (Meta docs, Graph API v27.0, read Jan 2027)

- Verify: `GET ?hub.mode=subscribe&hub.verify_token=…&hub.challenge=…` → return the challenge.
- Signature: `X-Hub-Signature-256: sha256=<hex>`, a SHA-256 HMAC with the app secret over the payload bytes.
- Inbound: `entry[].changes[].value` with `metadata.phone_number_id`, `contacts[]`, `messages[]` (`from`, `id`, `timestamp`, `type`, type object) or `statuses[]`.
- Send: `POST /{version}/{phone_number_id}/messages`; reply buttons: max 3, title ≤ 20 chars, body ≤ 1024.
- Media: `GET /{version}/{media_id}` → `url` (valid 5 minutes), then GET it with the same bearer token. Voice notes are OGG/Opus.
- Outside the customer service window only templates; a free-form send fails with error 131047.
- Webhooks are retried for up to 36 hours; respond 200; deduplicate yourself.
- Not confirmed from the docs (handled defensively): the audio webhook object's exact fields, and the text body limit (we split at 4096).

## Design decisions

**Queue in MongoDB, not a broker.** `wa_inbound` is the dedupe table and the queue at once: a unique index on `message_id`, a `status` (queued → processing → done / failed / merged), `attempts`, `lease_until`, `retry_at`. `find_one_and_update` is the atomic claim. At our volume a broker (Redis, SQS) adds a moving part without a benefit; the interface (`claim`, `process`) would not change.

**Idempotent sends.** Every outbound message has a key (`reply:<wamid>:<part>`, `approval:<action>:<number>`, `update:<id>`, `ofd:<order>:<date>`, `cod:<order>`) with a unique index in `wa_outbox`. The record is inserted before the send; a duplicate key means "already sent or in flight". Trade-off: if the process dies between the insert and the HTTP call, that part is never sent (at-most-once per part). For chat replies that is the better failure than a double message.

**Worker inside the API process** by default (`CHANNEL_WORKER=on`), or alone with `python -m channels.worker`. One worker processes in `received_at` order, so a shopper's messages stay in order.

**Verification unchanged.** WhatsApp authenticates the sender's number, so it could count as the phone half of verification. We left the flow identical to the web (phone + order ID or email typed by the shopper) so the same evals apply; using the WhatsApp number is a later improvement that needs its own eval cases (a number shared by a family, a shopper writing for someone else).

**Shopper-facing update text.** Store updates in `store_updates` are written for the model ("REJECTED by the seller … Explain this kindly"). Pushing those to a phone would leak instructions, so `notify.shopper_text` writes a separate shopper version. A test checks no instruction words reach the shopper.

**Widget security.** The widget receives only `start`, `delta`, `status`, `replace`, `done {reply, with_human, handed_off}`. Session IDs must match `^[A-Za-z0-9_-]{16,64}$`. A seller can set `sellers.widget.allowed_origins`. The widget title is stripped of `<>&"` before it's placed in the shadow DOM.

## Live checks (temporary server on port 8011, in-memory store)

| Check | Result |
| --- | --- |
| Voice note (macOS `say`, WAV) through `/api/whatsapp/simulate` | Transcript "where is my order ORD1012? My phone number is 98001-10137"; the background worker verified Priya and replied with the Ekart tracking, without a manual `/process` call |
| Bad signature on `/webhooks/whatsapp` | 401 |
| Same signed webhook 3× | queued 1, duplicates 1, duplicates 1; one reply |
| Widget `POST /widget/desi-threads/chat` with an Origin header | 200, `access-control-allow-origin: *`, events `start/status/delta/done` only |
| `/widget/demo`, `/widget/widget.js` | 200 |

## Connecting a real WhatsApp number (not done here: needs a Meta app)

1. In Meta for Developers, create an app of type Business and add the WhatsApp product. Meta gives a test number and lets you add up to 5 recipient numbers.
2. Copy the **phone number ID** into the seller's record (`sellers.whatsapp.phone_number_id`) and put your number in `approvers`.
3. Create a **System User** token with `whatsapp_business_messaging` permission → `WHATSAPP_TOKEN`. App secret → `WHATSAPP_APP_SECRET`.
4. Expose the server over HTTPS (for example a tunnel) and set the webhook URL to `https://…/webhooks/whatsapp` with your `WHATSAPP_VERIFY_TOKEN`; subscribe to the `messages` field.
5. Submit the three templates in `channels/templates.py` in WhatsApp Manager (category Utility) and wait for approval.

With `WHATSAPP_TOKEN` set, the simulator refuses to run and every send goes to Meta.

## Bugs found

| Bug | Found by | Fix |
| --- | --- | --- |
| `KeyError: conversation_id`: `sessions.touch` upserted a session without a chat | Offline tests | A session without `conversation_id` starts a new chat |
| A failing message retried 3 times within one worker pass | Offline tests | `retry_at` backoff (10 s × attempt) |
| A turn with a human in charge stored `steps: None`; the eval summed steps and one crash killed the whole suite run | First full WhatsApp eval run | Worker stores only present keys (steps and cost default 0); `run_single` turns a crash into a failed case |
| Widget showed a reply twice after reloading history | Reading the code | History after a live turn only marks IDs as seen |
| Widget listened for `retract`; the chat emits `replace` | Reading `agent/chat.py` | Use `replace` |
| One Hinglish reply to "Hi, is there a COD fee?" | Live simulator | 0/10 direct and 0/10 via WhatsApp on retry; rare Haiku drift. New case `lang-english-stays-english` |

## Cost of this phase

About ₹700 of model calls: the web and WhatsApp full runs (₹315 + ₹173, plus the crashed first WhatsApp run), smoke runs, 20 language checks, and the live checks (transcription about ₹0.05).

## Not done (stretch)

- COD-to-prepaid nudges and NDR (failed delivery) recovery flows.
- Using the WhatsApp number as the phone half of verification (needs its own eval cases).
- Delivery and read statuses (`statuses[]`) are ignored; they could feed the dashboard.

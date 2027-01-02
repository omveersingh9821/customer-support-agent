# Phase 10, simply explained: the bot leaves the test console

> **In one sentence:** shoppers can now reach the same bot from a chat bubble on the seller's website (one script tag) or from WhatsApp, where messages arrive through a checked, de-duplicated queue, voice notes are turned into text, the seller approves returns with a button on their phone, and the bot can send "out for delivery" and "confirm your COD order" messages first.

The pictures are diagrams: GitHub shows them automatically. In VS Code, install the "Markdown Preview Mermaid Support" extension to see them in preview.

Want every technical detail? See [detailed/phase-10-detailed.md](detailed/phase-10-detailed.md).

---

## Before and after

| | Phase 9 | Phase 10 |
| --- | --- | --- |
| Where shoppers chat | Only our test console | **A chat bubble on any website**, and **WhatsApp** |
| Adding the bot to a shop | Not possible | **One `<script>` tag** |
| WhatsApp sends the same message twice | n/a | **Answered once**, always |
| A slow model reply | The console waits | Webhook answered in ~1 ms; a **queue and a worker** do the slow part |
| Voice notes | n/a | **Transcribed**, then handled like typed text |
| Seller approves a return | In the console | Also with an **Approve button on WhatsApp** |
| Bot messages first | Never | **"Out for delivery" and "confirm your COD order"** templates |
| What the shopper's browser receives | Everything (it was our console) | **Only the reply**: no costs, no tool data, no model names |

---

## Word list: simple definitions

| Word | Simple meaning | Everyday example |
| --- | --- | --- |
| **Channel** | A way a shopper reaches us: the website widget, WhatsApp. | Phone, email and walk-in counter of one shop |
| **Adapter** | Code that turns one channel's format into ours, and our reply back into theirs. | A translator at the counter |
| **Widget** | The chat bubble a shop adds to its website. | A bell on the shop counter |
| **Webhook** | WhatsApp calling *our* URL when a message arrives. | A doorbell: they ring, we answer |
| **Signature** | A code WhatsApp adds to each webhook, made with a secret only we and WhatsApp know. | A wax seal on a letter |
| **Deduplication** | Making sure a message that arrives twice is handled once. | A cashier who won't stamp the same receipt twice |
| **Queue** | A list of messages waiting to be handled, in order. | The token system at a bank |
| **Worker** | The program that takes messages off the queue and answers them. | The bank teller calling the next token |
| **Idempotent** | Doing it twice has the same effect as doing it once. | Pressing a lift button again doesn't call two lifts |
| **24-hour window** | WhatsApp lets a business send normal messages only within 24 hours of the shopper's last message. | A shop may call back only if you called today |
| **Template** | A message pre-approved by WhatsApp, the only kind allowed outside the window. | A printed form letter |
| **Transcription** | Turning speech into text. | A stenographer |
| **CORS** | Browser rules for which websites may call our server. | A guest list at the door |

---

## 1. One format for every channel

**Simple definition:** every channel's message is turned into the same shape (`Inbound`: who, what kind, the text), so the agent never knows or cares where it came from.

**Everyday comparison:** a shop with a phone line, an email inbox and a counter. Every request is written on the same ticket before it reaches the staff.

```mermaid
flowchart LR
    W["Website widget"] --> A1["Web adapter"]
    WA["WhatsApp"] --> A2["WhatsApp adapter"]
    A1 --> I{{"One format:<br/>who, kind, text"}}
    A2 --> I
    I --> AG["The same agent<br/>(tools, RAG, approvals, memory)"]
    AG --> F1["Web: streamed text"]
    AG --> F2["WhatsApp: *bold*, short parts,<br/>buttons, templates"]
```

**In our project:**
- `channels/base.py` holds the shared format and the WhatsApp formatter: `**bold**` becomes `*bold*`, headings become bold lines, and long replies are split into parts WhatsApp accepts.
- Each WhatsApp number (or widget browser) gets **one chat** that continues until a day of silence. Across chats, the Phase 7 profile remembers the shopper.

**Remember:** adapters at the edges, one agent in the middle. A new channel (Instagram, email) is one new adapter.

---

## 2. The web widget: one script tag

**Simple definition:** the seller pastes one line into their website; a chat bubble appears.

```html
<script src="https://our-server/widget/widget.js" data-seller="desi-threads" defer></script>
```

**Everyday comparison:** a bell you screw onto a shop counter. No rebuilding the shop.

**In our project:**
- `web/widget/widget.js` draws the bubble inside a **shadow DOM**, a walled-off area the shop's own styles can't reach (and ours can't leak out).
- A random **session ID** in the browser keeps the chat going after a page reload.
- Replies **stream** word by word; a 📎 button attaches return photos.
- The widget is **public**, so the server sends only the reply text and "Looking that up…". Costs, tool results and model names never reach the browser. A test checks this.
- A seller can lock the widget to their own website (allowed origins).
- Try it: open **/widget/demo**, a pretend Desi Threads shop page.

**Remember:** anything sent to a browser is public. Filter on the server, not in the page.

---

## 3. WhatsApp: check, de-duplicate, queue, answer

**Simple definition:** WhatsApp rings our webhook for every message. We check its seal, note the message ID, put it in a queue and say "got it" at once. A worker answers from the queue.

**Everyday comparison:** a bank's token machine. You get a token immediately; the teller calls you when ready; a second token for the same visit is refused.

```mermaid
sequenceDiagram
    participant WA as WhatsApp (Meta)
    participant H as Our webhook
    participant DB as MongoDB
    participant W as Worker
    participant AG as Agent
    WA->>H: message (signed)
    H->>H: check signature
    H->>DB: insert message ID (unique)
    H-->>WA: 200 OK in ~1 ms
    WA->>H: same message again (retry)
    H->>DB: insert again → "duplicate", ignored
    H-->>WA: 200 OK
    W->>DB: claim next message (queued → processing)
    W->>AG: run the turn
    AG-->>W: reply
    W->>WA: send (once per key)
```

**Why each step:**

| Step | Why |
| --- | --- |
| Check the signature | Anyone can call a public URL. Only WhatsApp knows the secret that makes the seal. |
| Unique message ID | WhatsApp retries for up to 36 hours if we're slow or down, so the same message can arrive many times. |
| Answer at once, work later | A model turn takes seconds; WhatsApp wants a quick answer or it retries. |
| Claim before working | Two workers can't take the same message. |
| A key for every reply part | If the worker crashes after sending, the retry finds the key and doesn't send again. |
| A lease | A job whose worker died is picked up again after 3 minutes (at most 3 tries, then an apology). |
| Merge a burst | "hi" / "my order is late" / "ORD-1012" sent quickly get **one** answer, in order. |

**Remember:** on the internet, everything can arrive twice. Make every step safe to repeat.

---

## 4. The seller approves from WhatsApp

**Simple definition:** when a return needs the seller, their phone gets the request with **Approve** and **Reject** buttons. One tap resumes the paused workflow from Phase 5, and the shopper hears the result right away.

```mermaid
sequenceDiagram
    participant S as Shopper (WhatsApp)
    participant B as Bot
    participant WF as Return workflow
    participant O as Seller (WhatsApp)
    S->>B: "I want to return ORD-1026"
    B->>WF: request_return → waits for the seller
    WF->>O: card + [Approve] [Reject]
    O->>WF: taps Approve
    WF->>WF: return created (Phase 5 rules)
    WF->>S: "Good news: your return is approved, pickup on ..."
    WF->>O: "Done: ACT-... is now executed"
```

**In our project:**
- Only the seller's registered **approver numbers** can decide. The same button pressed from a shopper's phone does nothing (tested).
- The seller can also type `reject ACT-1234 worn item` to give a reason.
- The shopper's message is written for the shopper ("Good news: …"), not the note written for the model.

**Remember:** approvals go where the seller already is. A button on their phone beats a dashboard they have to open.

---

## 5. Voice notes and photos

**Simple definition:** a voice note is downloaded, turned into text by a transcription model, and then handled like a typed message. A photo is saved to the chat as return proof.

**In our project:**
- Transcription goes through the same gateway (`gpt-4o-transcribe`), with a hint that order IDs look like ORD-1012.
- A real test: a spoken "where is my order O R D one zero one two" became "where is my order ORD-1012?", and the bot answered with the tracking.
- If the voice note can't be understood, the bot asks the shopper to type instead of guessing.

**Remember:** turn every input into text as early as possible; then everything after it stays the same.

---

## 6. The 24-hour window and templates

**Simple definition:** WhatsApp lets a business send normal messages only within 24 hours of the shopper's last message. Outside it, only **templates** (form letters approved by WhatsApp) may be sent.

```mermaid
flowchart TD
    U["Something to tell the shopper<br/>(approval, human reply, update)"] --> Q{"Did the shopper write<br/>in the last 24 hours?"}
    Q -->|yes| T["Normal message"]
    Q -->|no| TP["Template: 'Update from {seller}: {text}'"]
```

**Our templates:**

| Template | When | Buttons |
| --- | --- | --- |
| `order_out_for_delivery` | Morning of delivery day | none |
| `cod_confirmation` | A COD order not yet shipped | Confirm order / Cancel order |
| `order_update` | Any update outside the window | none |

"Confirm order" records the confirmation. "Cancel order" starts a normal cancellation chat with the bot.

**Remember:** asking COD shoppers to confirm before shipping cuts refused deliveries, which cost the seller money both ways.

---

## Results: the exit criteria

| Exit criterion | Result |
| --- | --- |
| The same eval scenarios pass through both channels | **Yes.** All 152 tests through the widget path: **147 passed (97%)**. Through the WhatsApp path (signed webhook, duplicate delivery, queue, worker, WhatsApp formatting, seller decisions by button): **148 of 153 (97%)**. Direct: 149/152. Both passed the gate against the baseline |
| A duplicate webhook never produces a duplicate reply | **Yes.** Live: the same webhook sent 3 times got "queued, duplicate, duplicate" and **one** reply. Tests also cover a crashed job retried after its lease runs out: nothing is sent twice |
| A seller approves a return from WhatsApp | **Yes.** End-to-end test: shopper asks on WhatsApp → request waits → seller's phone gets Approve/Reject → tap → return created → shopper told. In the WhatsApp eval run, every "seller approves / rejects" case went through the buttons |

```mermaid
xychart-beta
    title "Tests passed, same cases, three ways in"
    x-axis ["Direct", "Web widget", "WhatsApp"]
    y-axis "passed (of 152)" 140 --> 152
    bar [149, 147, 147]
```

The few misses are the same general policy questions in every channel (the small model sometimes asks for verification first). They are a router question, not a channel one.

---

## Problems and how we handle them

| Problem | What it looks like | What we do |
| --- | --- | --- |
| Someone fakes a webhook | A POST to our URL with a made-up message | Signature check on the raw bytes → 401 |
| WhatsApp retries | The same message 2–3 times | Unique message ID: handled once |
| Worker crashes mid-reply | Half the parts sent | Lease runs out → retried; parts already sent are skipped by key |
| Model or gateway down | A turn fails | Retried after 10 s, then 20 s; after 3 tries an apology and no silence |
| Shopper sends 3 quick messages | "hi" / "late order" / "ORD-1012" | Merged into one turn, one answer |
| Voice note unclear | Empty transcript | "Couldn't hear that, could you type it?" |
| Outside 24 hours | Normal messages are refused (error 131047) | Send the `order_update` template |
| A person has the chat | Bot would talk over the human | Bot stays silent; the human's replies go to WhatsApp |
| A shopper presses a seller's button | Fake approval | Only approver numbers can decide |
| Widget on another site | Someone embeds the seller's chat | The seller can list allowed websites |

---

## Issues we hit while building

| Issue | What happened | Fix |
| --- | --- | --- |
| **Chat lookup crashed** | Recording "the shopper wrote just now" made a session record before it had a chat | Treat a session without a chat as new |
| **Instant retries** | A failed message was retried 3 times in the same second | Back off: 10 s, then 20 s |
| **The WhatsApp eval run crashed** | A turn where a human had the chat stored "steps = nothing", and one crash stopped all 152 tests | Store only real values; one crashing test now counts as a failure instead of stopping the run |
| **Duplicate bubbles in the widget** | Reloading the history re-added the reply just shown | Mark what's on screen as seen |
| **Draft-replace event name** | The widget listened for the wrong event when the output guard rewrote a reply | Use the real event name (`replace`) |
| **A Hinglish reply to an English question** | Seen once in the simulator | Measured: 0 of 20 on retry, in both paths. A rare drift, not a channel bug. Added a test case to catch it if it grows |

---

## Try it

```bash
uv run uvicorn app.main:app --reload
```

- **http://127.0.0.1:8000/widget/demo**: the demo shop page with the chat bubble.
- **http://127.0.0.1:8000/** → **WhatsApp** tab: two pretend phones (shopper and seller).
  - Type "I want to return ORD-1026, it's too big. Phone 98004 10548" with the shopper number set to `+91 98004 10548`.
  - Watch the seller's phone get **Approve / Reject**, tap Approve, and see the shopper get the pickup date.
  - Tick "deliver the webhook 3 times" to see duplicates ignored.
  - 🎤 records a real voice note from your microphone.
  - "Send COD confirmations" sends templates with Confirm / Cancel buttons.

Run the tests through a channel:

```bash
EVAL_CHANNEL=whatsapp uv run python -m evals.suite --quick
EVAL_CHANNEL=web      uv run python -m evals.suite --quick
```

---

## Quiz

<details><summary>1. Why does the webhook answer before the bot has replied?</summary>

WhatsApp wants a quick answer and retries if it doesn't get one. A model turn takes seconds, so the webhook only stores the message and a worker does the slow part.
</details>

<details><summary>2. WhatsApp sends the same message 3 times. What stops 3 replies?</summary>

The message ID has a unique index: the first insert succeeds, the next two fail as duplicates and are ignored.
</details>

<details><summary>3. The worker crashes after sending part 1 of a 2-part reply. What happens?</summary>

After its 3-minute lease the message is picked up again. Each part has a key ("reply:message ID:part"), so part 1 is skipped and only what's missing is sent.
</details>

<details><summary>4. Why check the signature on the raw bytes, not on the parsed JSON?</summary>

Parsing and re-writing JSON can change spacing or key order, and then the seal no longer matches. The seal was made over the exact bytes WhatsApp sent.
</details>

<details><summary>5. Why doesn't the widget receive the tool trace and cost, like the console does?</summary>

The widget runs in the shopper's browser, so anything it receives is public. The server filters events down to the reply text.
</details>

<details><summary>6. It's been 30 hours since the shopper wrote, and their return was approved. How do we tell them?</summary>

Outside the 24-hour window only templates are allowed, so we send the `order_update` template with the news as its text.
</details>

<details><summary>7. Why run the same 152 tests through each channel, instead of testing channels separately?</summary>

It proves the channel adds nothing wrong: formatting, merging, de-duplication and button approvals all sit in the path, and the scores should match direct mode. They did (97–98%).
</details>

---

## What's next

**Phase 11: multi-tenant onboarding and deployment.** A new seller signs up, uploads policies, connects a store and WhatsApp in a wizard, gets auto-generated test questions, and runs isolated from every other seller, in Docker, with usage limits.

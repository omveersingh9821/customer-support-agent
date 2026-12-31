# Phase 0, simply explained: the foundations

> **In one sentence:** we set up the project, made a pretend online shop full of orders, and asked Claude its first question while measuring what it cost.

The pictures are diagrams: GitHub shows them automatically. In VS Code, install the "Markdown Preview Mermaid Support" extension to see them in preview.

Want every technical detail? See [detailed/phase-0-detailed.md](detailed/phase-0-detailed.md).

---

## The big picture: what are we building?

A shopper asks a question, the support bot answers it using the shop's data and rules. By the end of the roadmap it looks like this:

```mermaid
flowchart LR
    S["Shopper<br/>'mera order kab aayega?'"] --> B["Support bot<br/>(our agent)"]
    B --> C["Claude<br/>(the AI brain)"]
    B --> O["Shop data<br/>orders, tracking"]
    B --> P["Shop rules<br/>returns, COD, shipping"]
    B --> H["Human support team<br/>when the bot is unsure"]
```

**Phase 0 built the ground floor:** the shop data, the rules files, and a first conversation with Claude. Nothing is "smart" yet.

```
Phase 0  ████░░░░░░░░░░░░░░░░  foundations: project, fake shop, first Claude call
Phase 1  ████████░░░░░░░░░░░░  a chat that remembers
Phase 2  ████████████░░░░░░░░  the bot can look up real orders (tools)
...      and so on to Phase 11
```

---

## Word list: simple definitions

| Word | Simple meaning | Everyday example |
| --- | --- | --- |
| **LLM** | A program that has read huge amounts of text and predicts good next words. Claude is one. | A very well-read assistant who answers in writing |
| **API** | A way for one program to ask another program for something. | Ordering food through an app instead of walking into the kitchen |
| **API call / request** | One question sent to Claude; one **response** comes back. | One message sent, one reply received |
| **Token** | A small piece of text the model reads or writes, roughly ¾ of an English word. | Words are chopped into Lego bricks; you pay per brick |
| **Input tokens** | Tokens you send (instructions, chat history, question). | The length of your letter |
| **Output tokens** | Tokens Claude writes back, including its hidden thinking. | The length of the reply |
| **Context window** | The most text Claude can look at in one request. | The size of the desk it works on |
| **Effort** | How hard Claude thinks before answering: `low` to `max`. | A quick reply vs. sleeping on it |
| **stop_reason** | Why Claude stopped writing. | "Done", "ran out of paper", "I won't answer that" |
| **Gateway (LiteLLM)** | A middle office all our Claude calls pass through. | The company's reception desk that forwards your letters |
| **Database** | Where data is stored permanently. | A cupboard of labelled files |
| **MongoDB** | The database we use. It stores data as documents. | A cupboard of folders, each folder one record |
| **Document** | One record in MongoDB, written like JSON. | One order slip |
| **Collection** | A group of similar documents. | The "Orders" drawer |
| **Index** | A shortcut that makes finding a document fast. | The index at the back of a book |
| **Seed data** | Pretend data we create for testing. | A practice exam paper |
| **Test** | Code that checks other code works. | A checklist a mechanic runs after a repair |
| **Endpoint** | One "address" on our server you can ask, like `/orders/ORD-1012`. | One counter in a government office |
| **`.env` file** | A private file holding passwords and keys. Never shared. | Your ATM PIN, written only in your own diary |

---

## Concept 1: Talking to Claude is a letter, not a phone call

**Simple definition:** an API call sends Claude a package (instructions plus your question). Claude reads it, writes a reply and forgets everything straight away.

**Analogy:** posting a letter to a brilliant expert who has no memory. Every letter must contain everything they need to know.

```mermaid
sequenceDiagram
    participant Us as Our code
    participant C as Claude
    Us->>C: Request: who you are (system), the question, effort, max length
    Note over C: Thinks, then writes
    C-->>Us: Response: the reply text, why it stopped, tokens used
    Note over C: Forgets everything
```

**What a response looks like (simplified):**

```
content:      [ thinking (hidden) ,  text: "Namaste! I can't see orders yet..." ]
stop_reason:  end_turn                  <- finished normally
usage:        input 153 tokens, output 209 tokens
```

**In our project:** `scripts/first_call.py` sends one question and prints the answer, tokens, cost and time. The shared code lives in `agent/llm.py`.

**Remember:** Claude has no memory between calls. If it needs to know something, you send it every time.

---

## Concept 2: Tokens, the unit everything is measured in

**Simple definition:** a token is a small chunk of text. Claude reads tokens and writes tokens, and you pay per token.

**Picture (rough illustration, not the exact split):**

```
"Where is my order ORD-1012?"
 [Where] [ is] [ my] [ order] [ ORD] [-] [101] [2] [?]      ≈ 9 tokens
```

Hindi and Hinglish usually need **more tokens per word** than English, so they cost a little more.

**Remember:** more text in or out means more tokens, which means more cost and more waiting.

---

## Concept 3: The context window is Claude's desk

**Simple definition:** the most text Claude can see in one request: its instructions, the whole chat so far, any data we give it, and its reply.

```
┌──────────────────────── Claude's desk (1 million tokens max) ────────────────────────┐
│  System prompt     Chat history so far     Data we looked up     Space for its reply   │
└──────────────────────────────────────────────────────────────────────────────────────┘
```

The desk is huge, but **every item on it costs money on every request**. So the real limit is your budget, not the desk size.

---

## Concept 4: How much does one answer cost?

**Simple definition:** cost = (input tokens × input price) + (output tokens × output price).

**Analogy:** a taxi meter that charges for the distance to the passenger *and* for the ride itself, with the ride (output) costing 5 times more per km.

Claude Opus 5.5 prices: **$4 per million input tokens**, **$20 per million output tokens**.

**Worked example (our real first run):**

```
Input:   153 tokens × $4  ÷ 1,000,000  = $0.00061
Output:  209 tokens × $20 ÷ 1,000,000  = $0.00418
                                 Total = $0.00479  ≈  ₹0.41  (at ₹85 per $)
```

Output was only 209 tokens but caused **87%** of the cost. Claude's hidden thinking counts as output too.

**Why it matters at scale:** ₹0.41 looks tiny, but 1,000 chats a day × several messages each adds up to lakhs of rupees a month. That's why later phases add caching (Phase 1) and cheaper models for easy questions (Phase 9).

**In our project:** `agent/pricing.py` does this sum, and tests check the maths.

---

## Concept 5: Effort, how hard Claude thinks

**Simple definition:** a setting from `low` to `max`. Higher effort means more thinking: sometimes better answers, always slower and more expensive.

**Our real measurement, same question ("Where is my order?"):**

```mermaid
%%{init: {"themeVariables": {"xyChart": {"plotColorPalette": "#b4441f"}}}}%%
xychart-beta
    title "Cost per answer (in paise): low vs high effort"
    x-axis ["low effort", "high effort"]
    y-axis "paise" 0 --> 80
    bar [41, 69]
```

| | Low effort | High effort |
| --- | --- | --- |
| Output tokens | 209 | 378 |
| Cost | ₹0.41 | ₹0.69 |
| Time | 3.1 s | 5.1 s |
| Better answer? | | **No**, same answer with more words |

**Remember:** start with `low`. Only raise effort when a test proves it gives better answers.

---

## Concept 6: Same question, different answers

**Simple definition:** Claude picks each word from several likely options, so wording changes between runs. This is normal.

**So how do we know the bot is good?** Not by one lucky answer. We test **many questions many times** and count how often the important *facts* are right (its **pass rate**). That's called an **eval** (from Phase 2 on).

```
One run:     "Looks great!"          <- can fool you
50 runs:     46 correct = 92% pass   <- tells the truth
```

---

## Concept 7: stop_reason, why Claude stopped

| stop_reason | Meaning | What we do |
| --- | --- | --- |
| `end_turn` | Finished normally | Show the answer |
| `max_tokens` | Ran out of the space we allowed; the answer is cut off | Allow more space, or ask for shorter replies |
| `refusal` | A safety check declined the request | Show a polite message; a backup model may answer instead |
| `tool_use` | Wants to use a tool (Phase 2) | Run the tool and send back the result |

**Remember:** always check `stop_reason` before trusting the text.

---

## Concept 8: Refusals and the backup model

**Simple definition:** sometimes a safety system declines a request. We turned on **fallbacks**: Claude's servers automatically retry on a backup model in the same call.

```mermaid
flowchart LR
    Q["Question"] --> M["Main model<br/>Opus 5.5"]
    M -->|"answers"| A["Reply to shopper"]
    M -->|"declines"| F["Backup model<br/>(automatic)"]
    F -->|"answers"| A
    F -->|"also declines"| P["Polite 'can't help with that'<br/>or hand to a human"]
```

---

## Concept 9: The gateway (LiteLLM)

**Simple definition:** our calls don't go straight to Anthropic. They go through the company's LiteLLM gateway, which forwards them.

```mermaid
flowchart LR
    A["Our code"] -->|"base URL + gateway key<br/>(from .env)"| G["Company LiteLLM gateway"]
    G --> AN["Anthropic<br/>(Claude)"]
    G -.->|"later: Phase 9"| O["Other AI providers"]
```

**Why companies use one:** one place for keys, spending limits and logs, and later the ability to switch AI providers.

**What changed for us:** almost nothing. We put the gateway's address and key in `.env`. Each answer gets a **call ID** from the gateway, useful when asking the gateway team "what happened to this call?".

---

## Concept 10: MongoDB, our filing cabinet

**Simple definition:** MongoDB stores each record as a **document** (like a JSON object). Similar documents live in a **collection**.

```
Database: seller_support
├── sellers     (1 document)    Desi Threads, its tone and languages
├── customers   (20 documents)  name, phone, city
├── orders      (50 documents)  product, amount, status, shipment
└── returns     (3 documents)   which order, reason, status
```

**One order document (simplified):**

```json
{
  "order_id": "ORD-1012",
  "customer_id": "CUST-001",
  "product_name": "Men's Linen Kurta",
  "amount_inr": 1299,
  "payment_mode": "prepaid",
  "status": "out_for_delivery",
  "shipment": { "courier": "Ekart", "awb": "EK1405126228", "last_scan_city": "Jaipur" }
}
```

### Embed or keep separate?

**Simple rule:** if two things are always read together and one belongs to the other, put one *inside* the other (embed). If something has its own life, give it its own collection.

```mermaid
flowchart TB
    subgraph Embedded["Embedded: shipment lives INSIDE the order"]
        O1["Order ORD-1012<br/>└ shipment: Ekart, Jaipur"]
    end
    subgraph Separate["Separate: returns have their own collection"]
        O2["Order ORD-1001"] -.-|"order_id"| R["Return RET-001<br/>status: pending approval"]
    end
```

- **Shipment inside the order:** "where is my order?" needs both, so one lookup answers it.
- **Returns separate:** a return has its own journey (requested → approved → picked up → refunded), and approvals come in Phase 5.

### Index: the book's index

Without an index, MongoDB reads **every** order to find ORD-1012. With an index, it jumps straight there. With 50 orders you can't tell the difference; with 50 lakh you can.

### Validator: the bouncer

MongoDB accepts anything by default, even `"status": "Delivred"`. A **validator** is a rule the database enforces: only real statuses get in. Bad data is rejected at the door.

---

## Concept 11: Pretend shop data, the same every time

**Simple definition:** `store/seed.py` creates 50 orders for the shop "Desi Threads". It uses a **fixed date** (31 Dec 2026) and a **fixed random seed**, so the data is identical on every run.

**Why fixed?** If "today" changed every day, an order that was "late" yesterday might not be late today, and tests would pass one day and fail the next.

**The tricky cases are there on purpose:**

```mermaid
pie showData
    title "50 seeded orders by status"
    "Delivered" : 18
    "Shipped" : 10
    "Placed" : 6
    "Out for delivery" : 6
    "Returned to seller (RTO)" : 5
    "Cancelled" : 5
```

| Tricky case | Why the bot must handle it |
| --- | --- |
| 4 late shipments | Apologise and set expectations, don't pretend all is fine |
| 19 Cash on Delivery orders | COD has different fees and refund rules |
| Sale and innerwear items | Usually not returnable |
| Deliveries inside and outside 7 days | Return allowed vs. window closed |
| Customers with 5 or 6 orders | "Where is my order?" means: which one? |
| 3 existing returns | "What's happening with my return?" |

---

## Concept 12: Our server and its endpoints

**Simple definition:** a server waits for requests and answers them. Each **endpoint** is one address you can ask.

**Analogy:** a waiter. You ask for `/orders/ORD-1012`, the waiter fetches it from the kitchen (MongoDB) and brings it back.

```mermaid
sequenceDiagram
    participant B as Browser
    participant S as Our server (FastAPI)
    participant D as MongoDB
    B->>S: GET /orders/ORD-1012
    S->>D: find order ORD-1012
    D-->>S: the order document
    S-->>B: order + customer details (JSON)
```

**Try it:** start the server (`uv run uvicorn app.main:app --reload`), then open http://127.0.0.1:8000/orders/ORD-1012.

---

## Concept 13: Tests, the safety net

**Simple definition:** small programs that check our code still works. Run them after every change.

```
        ▲   Integration tests (3)   real Atlas database   slower, need internet
       ▲▲▲  Unit tests (many)       fake in-memory DB     instant, free, offline
```

- **Unit tests** use a fake MongoDB in memory (`mongomock`): fast, and they can't break real data.
- **Integration tests** use the real Atlas database, to catch things the fake can't (like the validator "bouncer").

**Run them:** `uv run pytest -q` for unit tests; `uv run pytest -m integration -q` for Atlas.

---

## Concept 14: Secrets stay in `.env`

**Simple definition:** passwords and keys go in `.env`, which git ignores, so they're never uploaded to GitHub. `.env.example` shows which settings exist, with empty values.

```
.env           ANTHROPIC_API_KEY=sk-...real...   <- private, ignored by git
.env.example   ANTHROPIC_API_KEY=                <- shared, no secrets
```

**If a key ever leaks:** cancel it immediately and make a new one. Deleting the file is not enough, because git history keeps it.

---

## Problems and how we tackle them

| Problem | What it looks like | What we do |
| --- | --- | --- |
| Messy order ID | "ord-1012 " with spaces or lowercase | Clean it up before searching (trim, uppercase) |
| Messy phone number | "+91 98001 10137", "09800110137" | Compare only the last 10 digits |
| Bot has no data | "Where is my order?" | Tell it never to guess; in Phase 2 give it a lookup tool |
| Different answer each time | Wording changes | Normal; test facts across many runs |
| Too many requests | Error 429 | The SDK retries automatically; then show a friendly message |
| Wrong key | Error 401 | Clear message: "check ANTHROPIC_API_KEY in .env" |
| Answer cut off | `stop_reason: max_tokens` | Allow more space or ask for shorter replies |
| Tests pass today, fail tomorrow | Date-based checks | Use a fixed "today" in test data |
| Old tutorial code fails | Error 400 on `temperature` | The API changed; check current docs |
| "Can't convert ObjectId" | MongoDB's own `_id` field | Leave `_id` out of every result |
| Slow search with many orders | Pages take seconds | Add an index on the fields you search |
| Bad data saved | `"status": "Delivred"` | Validator rejects it |
| Atlas won't connect | Timeout or "bad auth" | Timeout: allow your IP. Bad auth: fix the database user or password |
| One shop sees another's orders | Data leak | Every query includes `seller_id` (enforced in Phase 11) |

---

## Issues we hit while building

| Issue | Fix | Lesson |
| --- | --- | --- |
| Mac had Python 3.9 | `uv` installed Python 3.12 just for this project | Each project can pin its own Python |
| No API key at first | Tested with a fake key: a "401" proved everything else was right, for free | You can check wiring without spending money |
| Roadmap used `temperature` | Current Claude rejects it; compared effort low vs high instead | Tutorials go out of date fast |
| Opus 5.5 defaults to medium effort | Always set effort ourselves | Never rely on hidden defaults |
| Script couldn't import its helpers | Run it as `python -m scripts.first_call` | How Python finds files |
| Switched SQLite → MongoDB midway | Kept the same function names and the same data | A thin data layer makes swaps cheap |
| Fake MongoDB can't run validators | Unit tests skip them; Atlas tests check them | Know your test fake's limits |
| Gateway gives no Anthropic request ID | Use the gateway's call ID instead | Gateways change small details |
| Atlas "bad auth" | Fixed the database user's password in `.env` | Database user ≠ Atlas login |

---

## What you can do now

```mermaid
flowchart LR
    A["Start server"] --> B["Open the console<br/>127.0.0.1:8000"]
    B --> C["Browse 50 orders"]
    B --> D["Look up a customer by phone"]
    B --> E["Ask Claude a question<br/>see tokens and ₹ cost"]
```

```bash
uv sync                                      # install everything
uv run uvicorn app.main:app --reload         # start the server, open http://127.0.0.1:8000/
uv run pytest -q                             # run the tests
uv run python -m scripts.first_call          # ask Claude one question from the terminal
```

---

## Quick quiz (answers hidden: click to open)

<details><summary>1. Why must we send the whole chat to Claude every time?</summary>

Claude has no memory between calls. Each request must carry everything it needs to know.
</details>

<details><summary>2. Output was 209 tokens and input 153. Which cost more, and why?</summary>

Output, by far (about 87% of the cost). Output tokens cost 5 times more than input tokens, and hidden thinking counts as output.
</details>

<details><summary>3. Why is "today" fixed at 31 Dec 2026 in the seed data?</summary>

So "late" orders stay late every day and tests give the same result every time.
</details>

<details><summary>4. Why is the shipment inside the order, but returns in their own collection?</summary>

The shipment is always read with its order (one lookup). A return has its own journey and approvals, so it gets its own collection.
</details>

<details><summary>5. High effort cost 70% more. Should we use it?</summary>

Not for this question: the answer was no better. Use high effort only where a test proves it helps.
</details>

<details><summary>6. stop_reason is "max_tokens". What happened?</summary>

The answer was cut off because it hit the length limit. Allow more space or ask for shorter replies.
</details>

**Next:** [Phase 1, simply explained](phase-1.md): a chat that remembers and streams its replies.

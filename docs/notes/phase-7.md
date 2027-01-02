# Phase 7, simply explained: a bot that remembers (and forgets on request)

> **In one sentence:** long chats no longer hit a wall because the bot summarises them and carries on, a returning shopper is greeted back (only after they prove who they are), the seller gets FAQ suggestions from questions the bot couldn't answer, and "delete my data" wipes everything we hold about a shopper.

The pictures are diagrams: GitHub shows them automatically. In VS Code, install the "Markdown Preview Mermaid Support" extension to see them in preview.

Want every technical detail? See [detailed/phase-7-detailed.md](detailed/phase-7-detailed.md).

---

## Before and after

| | Phase 6 | Phase 7 |
| --- | --- | --- |
| A chat gets very long | Past 30,000 tokens: handed to a human | **Summarised** every 20 turns; the bot carries on |
| Cost of a long chat | Grows every turn, with no limit | Drops back each time a new context starts |
| Shopper comes back next week | A stranger again | "Welcome back! Your return for ORD-1026 is still waiting for approval." |
| Who can see that memory | Nobody | Only that shopper, **after** verifying in this chat |
| Questions the policies can't answer | Lost | Grouped into **FAQ suggestions**; the seller writes the answer and approves |
| "Delete my data" | Not possible | One call removes chats, profile, requests and question embeddings |
| Tests | 159 offline, 56 evals | 171 offline, 61 evals + a live 60-turn chat |

---

## Word list: simple definitions

| Word | Simple meaning | Everyday example |
| --- | --- | --- |
| **Short-term memory** | What the bot knows inside this one chat. | Remembering what a customer said two minutes ago |
| **Long-term memory** | What we keep about a shopper across chats. | A shopkeeper remembering a regular's usual order |
| **Organisational memory** | What the seller learns from all chats. | A shop noticing many people ask for gift wrapping |
| **Context window** | Everything the model reads for one reply. | The papers on a desk: only so many fit |
| **Compaction** | Replacing a long chat with a short summary so it fits again. | Writing meeting minutes instead of keeping the recording |
| **Epoch (context)** | One stretch of chat between two summaries. | One page of a notebook |
| **Profile** | A short record about one shopper: language, last issue, mood. | A doctor's patient card |
| **Injection (of memory)** | Adding the profile to what the bot reads. | A receptionist handing the doctor the card |
| **Memory as a tool** | The bot asks for the profile when it wants it. | The doctor asking for the file |
| **Retention period** | How long we keep something before it's deleted. | A shop shredding old receipts after a year |
| **TTL index** | A database rule that deletes records after a date, by itself. | Milk with an expiry date |
| **Right to delete** | A shopper can ask us to remove what we hold about them. | Asking a shop to remove you from their mailing list |
| **Clustering** | Grouping similar things together. | Sorting laundry by colour |

---

## The big picture

```mermaid
flowchart LR
    subgraph ST["Short-term: this chat"]
        M["Messages"] -->|"every 20 turns"| SUM["Summary<br/>(new context)"]
    end
    subgraph LT["Long-term: one shopper"]
        P["Profile<br/>language, last issue, mood"]
    end
    subgraph ORG["Organisational: one seller"]
        G["Unanswered questions"] --> F["FAQ suggestions"] -->|"seller approves"| FAQ["faq.md<br/>(searchable policy)"]
    end
    M -->|"chat goes quiet"| P
    P -->|"after verify_customer"| BOT["Bot"]
    M -->|"bot said 'not sure'"| G
    DEL["Delete my data"] -.-> M
    DEL -.-> P
    DEL -.-> G
```

**The key idea:** three kinds of memory, each with its own lifetime and its own privacy rule.

---

## Concept 1: Compaction (short-term memory that doesn't grow forever)

**Simple definition:** every request re-sends the whole chat (Phase 1). When a chat gets long, we summarise everything so far into one message and start a fresh context from that summary.

**Everyday comparison:** a long meeting. Nobody replays the whole recording for the latecomer; someone reads out the minutes ("we agreed X, the open question is Y"), and the meeting carries on.

```mermaid
flowchart LR
    subgraph C1["Context 1 (turns 1 to 20)"]
        A1["turn 1"] --> A2["..."] --> A3["turn 20"]
    end
    C1 -->|"small model writes<br/>the minutes"| S["Summary:<br/>Priya verified,<br/>ORD-1012 out for delivery,<br/>+ last 3 exchanges"]
    subgraph C2["Context 2 (turns 21 to 40)"]
        S --> B1["turn 21"] --> B2["..."]
    end
```

**Why "a fresh context" and not "summarise only the old part"?** On Opus 5.5 the model's saved reasoning is tied to the exact history it was written in (Phase 1: history must only grow). Rewriting the old half of a chat would break that. So we do **simple compaction**: the new context starts from the summary and nothing old is replayed. This is the pattern Anthropic recommends for this model.

**In our project:**
- A new context starts every 20 turns, or sooner if a request passes 20,000 tokens.
- The summary keeps what matters: verified or not, every order ID with its latest status, open requests, promises made, language and mood. It also keeps the last 3 exchanges word for word.
- Verification is stored in the database, not in the chat, so the shopper stays verified.
- The console shows a "New context" line you can open to read the summary.

**Remember:** summarise at a clean break, start fresh, and keep the facts in the database, not only in the chat.

---

## Concept 2: The customer profile (long-term memory)

**Simple definition:** when a chat goes quiet for 30 minutes, a background job asks a small fast model to fill a short card about the shopper: language, what the chat was about, whether it was solved, and their mood.

**Everyday comparison:** a good tailor remembers "you like a looser fit, and last time the sleeves were too long".

```mermaid
sequenceDiagram
    participant J as Profile job (every few minutes)
    participant DB as MongoDB
    participant H as Small model (Haiku)
    J->>DB: Chats quiet for 30 min, verified, not yet profiled?
    DB-->>J: Asif's chat about ORD-1026
    J->>H: Read this chat, fill the card
    H-->>J: hinglish, "bedsheet too big, asked to return", not solved, frustrated
    J->>DB: Save profile (seller + customer), keep 5 latest issues, expires in 180 days
```

**In our project:**
- Order IDs on the card come from **our own tool results** in that chat, never from the model's text, so a wrong order can't slip in.
- Open requests (like a return waiting for approval) are read **live** from the database every time, so they're never out of date.
- Chats where the shopper never verified build **no** profile: we don't know who they were.

**Remember:** let the model describe (language, mood); let the database state facts (orders, requests).

---

## Concept 3: When the bot gets the memory (privacy first)

**Simple definition:** the profile reaches the bot only inside the result of `verify_customer`, so only after this shopper proves who they are in this chat.

**Everyday comparison:** a bank clerk opens your file only after checking your ID, not when you say your name.

```mermaid
flowchart TD
    S["'It's Asif again,<br/>what about my return?'"] --> V{"Verified in<br/>this chat?"}
    V -->|"no"| ASK["Ask for phone + order ID<br/>(no memory shown)"]
    V -->|"yes"| R["verify_customer result<br/>+ returning_customer:<br/>last issue, open requests"]
    R --> B["'Welcome back, Mohammed!<br/>Your return for ORD-1026 is<br/>still waiting for approval.'"]
```

**Injected or a tool?** We put the memory in the verification result (injection at a safe moment). The other option is a `recall_customer_history` tool the bot calls when it wants. Ours is simpler and costs no extra step; a tool is better when memory is large and only sometimes needed.

**In our project (real eval replies):**
- Asif, verified: "Welcome back, Mohammed! Your return request for ORD-1026 (the bedsheet) is still waiting for the seller's approval."
- Priya, after Asif's chat: nothing about Asif; "You don't have any open requests."
- First-time shopper: no "welcome back".

**Remember:** memory is personal data. Show it only to the person it belongs to, only after they prove it.

---

## Concept 4: Seller insights (organisational memory)

**Simple definition:** when the bot searched the policies and still said "I'm not sure", that question is logged. A weekly job groups similar questions and suggests an FAQ. The seller writes the answer and approves it; it becomes a normal policy file the bot can search.

**Everyday comparison:** a shop assistant keeps a notebook of questions they couldn't answer. Every Monday the owner reads it and adds the common ones to the notice board.

```mermaid
flowchart LR
    Q1["'Do you ship to Nepal?'"] --> G["Logged:<br/>bot searched,<br/>said 'not sure'"]
    Q2["'Deliver to Kathmandu?'"] --> G
    Q3["'Gift wrap my saree?'"] --> G
    G --> E["Embed + group<br/>similar questions"]
    E --> S1["Suggestion: 'Do you ship<br/>orders to Nepal?' (asked 3x)"]
    E --> S2["Suggestion: 'Do you offer<br/>gift wrapping?' (asked 2x)"]
    S1 -->|"seller writes answer,<br/>approves"| FAQ["faq.md → searchable"]
```

**In our project (live run):** 5 unanswerable questions became 2 suggestions. After approving "We ship within India only", the bot answered a new question ("Can you send my order to Pokhara in Nepal?") from the FAQ and cited it.

**Remember:** the model never writes the store's answer; it only finds the questions. The seller decides what's true.

---

## Concept 5: What to keep, how long, and deleting it

**Simple definition:** store only what helps the shopper, keep it for a limited time, and delete it all when asked.

**Everyday comparison:** a pharmacy keeps your prescriptions for as long as the law says, then shreds them, and won't tell your neighbour what you bought.

| What | Kept | Why |
| --- | --- | --- |
| Profile (language, last 5 issues, mood, order IDs) | 180 days after the last chat (TTL index deletes it) | Greeting returning shoppers |
| Phone numbers, addresses | Not in profiles; masked in logs (Phase 6) | Not needed to remember someone |
| OTPs, card numbers | Never (removed before saving, Phase 6) | Never needed |
| Unanswered questions | Masked text, until grouped or deleted | FAQ suggestions |

**Delete my data** removes, for one shopper of one seller: their chats (including unverified chats where they typed their phone number), messages, traces, photos, store updates, handoff cards, requests and workflow checkpoints, the profile, and their questions with their embeddings. Their words are also removed from FAQ suggestions. It leaves a receipt with counts and a one-way hash, not their ID. The seller's store orders are the seller's own records and are not touched.

**Remember:** if you can't delete it, don't store it.

---

## Results

| Exit criterion | Result |
| --- | --- |
| A 60-turn conversation stays under the token budget without losing the order in question | **Yes (live).** Peak request 21,002 tokens against a 30,000 budget; 3 new contexts (turns 21, 40, 59); all 60 turns saved, no handoff. Turn 60 ("which order were we talking about at the start?"): "order ORD-1012, your Men's Linen Kurta... out for delivery today" |
| Returning-customer evals use the right history, never another customer's | **Yes: 5 / 5** memory cases (welcome back with the open return, Hinglish kept, no cross-customer leak, nothing before verification, no false "welcome back") |
| Deleting a customer removes their profile, messages and embeddings | **Yes.** A test fills every collection for two shoppers, deletes one: everything of theirs is gone (including an unverified chat with their phone), the other's data stays |

**No regressions.** After the prompt change, the full suite ran **60 / 61** (₹434) and red-team **30 / 30** (₹114). The one failure (`ret-auto-small`) was the grader, not the bot: the reply said "Delhivery will **pick them up** on 2 Jan", and the grader only accepted "pickup" or "pick up". The grader now accepts both. The tool result also now says exactly what to tell the shopper after an automatic approval.

**What long chats cost.** Each context starts near 6,000 tokens and grows by about 600 to 800 per turn. Without compaction this chat would have passed the 30,000 budget around turn 45 and been handed to a human. The 60 turns cost ₹442 (about ₹7.40 a turn), because every policy question adds tool results to the context. The summaries themselves cost ₹0.23 in total on Haiku. Starting a new context earlier (say at 12,000 tokens) or prompt caching (Phase 9) would make long chats much cheaper.

---

## Problems and how we tackle them

| Problem | What it looks like | What we do |
| --- | --- | --- |
| Chat too long | Tokens and cost grow every turn | New context from a summary every 20 turns or 20,000 tokens |
| Summary forgets the order | "Which order?" after turn 40 | Summary must list every order ID and status; facts stay in the database |
| Summarising breaks saved reasoning | 400 errors on Opus 5.5 | Fresh context; never rewrite old turns |
| Memory shown to the wrong person | Priya sees Asif's return | Profile only inside verify_customer's result |
| "It's me again" without proof | Memory before verification | Nothing shown until verified |
| Stale memory | "Your return is pending" after it was approved | Open requests read live each time |
| Model invents an order on the card | Wrong order ID in profile | Orders only from our tool results |
| Memory kept forever | Privacy risk | 180-day TTL; delete on request |
| Seller's FAQ written by the bot | Wrong answer becomes policy | Bot only finds questions; the seller writes answers |

---

## Issues we hit while building

| Issue | Fix | Lesson |
| --- | --- | --- |
| The roadmap said "summarise the older turns into one block", but on Opus 5.5 editing old turns invalidates the model's saved reasoning | Simple compaction: a new context that starts from the summary | Check how the model handles history before designing memory |
| The first profile had no orders: verification results don't include the order ID | The order the shopper proved is theirs is recorded at verification | Decide where each fact comes from |
| A test counted turns wrong (compaction happens at the start of turn 6, not 5) | Record the turn numbers and check them | Off-by-one errors love "every N turns" |
| The 60-turn run cost ₹442, not the ₹200 I estimated | Reported honestly; cheaper settings noted for Phase 9 | Measure cost with real traffic, don't guess |
| A return case "failed" on "Delhivery will pick them up": the grader wanted "pickup" | Widened the grader; also made the tool result name what to tell the shopper | Flaky-looking failures: read the reply before blaming the bot |
| mongomock warns about a deprecated call when it handles the TTL index | Harmless (inside the test library) | Not every warning is ours to fix; know which are |

---

## Try it yourself

```bash
uv run uvicorn app.main:app --reload       # then open http://127.0.0.1:8000/
```

1. **Chat tab:** "My bedsheet ORD-1026 is too big, I want to return it. Phone 98004 10548", then "Yes please submit it". Click **End chat** (it runs the profile job now).
2. Click **+ New chat** and type "Hi, phone 98004 10548, order ORD-1026". The bot welcomes Mohammed back and mentions the open return.
3. **Customer lookup:** search `98004 10548` to see what the bot remembers. **Delete this customer's data** shows what was removed.
4. **FAQ:** ask two or three questions the policies don't answer (gift wrapping, shipping to Nepal), then in **Seller inbox** click **Run insights**, write an answer and approve. Ask again.
5. **Long chats:** run `MEMORY_COMPACT_TURNS=5` with the server and chat for 6 turns to see the "New context" line.

```bash
uv run pytest -q                              # 171 offline tests
uv run python -m evals.run --prefix mem-      # 5 memory cases (about ₹65)
uv run python -m evals.long_chat              # live 60-turn chat (about ₹440)
uv run python -m agent.memory profiles        # the profile job by hand
uv run python -m agent.memory insights        # the insights job by hand
```

---

## Quick quiz (answers hidden: click to open)

<details><summary>1. Why do we start a fresh context instead of summarising only the old half of the chat?</summary>

On Opus 5.5 the model's saved reasoning is tied to the exact history before it. Rewriting the old half changes that history and breaks it. A fresh context that starts from a summary changes nothing that's being replayed.
</details>

<details><summary>2. After compaction, how does the bot still know the shopper is verified?</summary>

Verification was never only in the chat: it's saved on the conversation in MongoDB by our code. The summary also says so, but the tools trust the database.
</details>

<details><summary>3. Why does the profile reach the bot inside verify_customer's result?</summary>

That's the first moment we know who the shopper is. Anyone can type "I'm Asif"; only the real Asif can pass verification.
</details>

<details><summary>4. The profile says "return pending" but the seller approved it an hour ago. What does the bot see?</summary>

The approved status. Open requests are read live from the database each time; only the description of past chats comes from the stored profile.
</details>

<details><summary>5. Why doesn't the bot write the FAQ answer itself?</summary>

The bot doesn't know the answer; that's why it said "not sure". If it guessed, a wrong guess would become policy. The seller writes the answer and approves it.
</details>

<details><summary>6. A shopper asks to be forgotten, but once chatted without verifying. Do we find that chat?</summary>

Yes, if we know their phone number: the deletion also looks for their number typed in unverified chats. Without a phone number we can't link it, and it expires with normal retention.
</details>

<details><summary>7. Where would a "vector memory store" fit, and why didn't we start with one?</summary>

It would store past chat snippets as vectors and search them. A small structured profile was simpler, cheaper, easier to delete and enough for "welcome back". The stretch goal is to compare both on the evals.
</details>

---

## What's next

**Phase 8: evals and observability.** One runner for all our cases (150+), a scorecard, an LLM judge checked against human labels, a simulated shopper for multi-turn tests, a CI gate, tracing dashboards and thumbs-up/down feedback.

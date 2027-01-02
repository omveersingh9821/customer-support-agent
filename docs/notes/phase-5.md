# Phase 5, simply explained: the bot drafts, a person decides

> **In one sentence:** the bot can now run a whole return or cancellation (check the rules, collect the reason and photos, file the request), but anything that costs the seller money waits for a seller's click or a rule the seller wrote, and when the bot can't or shouldn't continue, it hands the chat to a human with a short card they can act on in under 30 seconds.

The pictures are diagrams: GitHub shows them automatically. In VS Code, install the "Markdown Preview Mermaid Support" extension to see them in preview.

Want every technical detail? See [detailed/phase-5-detailed.md](detailed/phase-5-detailed.md).

---

## Before and after

| | Phase 4 | Phase 5 |
| --- | --- | --- |
| What the bot can do | Look things up (read only) | Also **file** returns, exchanges and cancellations |
| Who says yes | Nobody needed to | A **seller rule** (e.g. returns under ₹500) or the **seller's click** |
| Return rules | Read from the policy text by the model | Also written **in code**, so the decision is exact |
| Waiting for a person | Not possible | The workflow **pauses** (hours, even a server restart) and resumes on the click |
| "I want a human" | "I'll connect you" (nothing happened) | A real **handoff**: the bot stops, a person gets a card and replies in the same chat |
| Seller screen | None | **Seller inbox** tab: approve or reject, handoffs, auto-approve rules |
| Tests | 100 offline, 35 evals | 122 offline + a real restart test, **56 evals** |

---

## Word list: simple definitions

| Word | Simple meaning | Everyday example |
| --- | --- | --- |
| **Read tool** | A tool that only looks things up. Safe to let the bot use freely. | Reading a bank statement |
| **Write tool** | A tool that changes something (creates a return, cancels an order). | Making a bank transfer |
| **Human in the loop** | A person must approve before a write happens. | A manager signing off an expense |
| **Pending action** | A request that has been filed but not yet decided. | An expense form waiting in the manager's tray |
| **Auto-approve rule** | A seller's rule that says yes to some requests without asking. | "Expenses under ₹500 don't need a signature" |
| **State machine** | A fixed list of statuses and the allowed moves between them. | A parcel: placed → shipped → delivered |
| **Workflow** | The steps a request goes through, in order, with its decisions. | The expense process from form to payment |
| **Durable execution** | A paused workflow is saved in the database, so it survives waiting and restarts. | A bookmark in a book you come back to next week |
| **LangGraph** | A library for writing workflows as a graph of steps, with saving and pausing built in. | A flowchart that can run |
| **Node / edge** | A node is one step; an edge is the arrow to the next step. | Boxes and arrows on a flowchart |
| **Checkpointer** | Saves the workflow's position after each step (ours saves to MongoDB). | Autosave in a game |
| **`thread_id`** | The name of one saved workflow run. Ours is the request ID. | The file name of a saved game |
| **`interrupt()`** | "Pause here and wait for a person." | A game that waits for you to press "Continue" |
| **`Command(resume=...)`** | "Continue the paused run, with this answer." | Pressing "Continue" |
| **Idempotent** | Doing it twice has the same effect as doing it once. | Pressing a lift button five times still calls one lift |
| **Handoff** | Passing the chat to a human; the bot goes quiet. | A call-centre bot transferring you to an agent |
| **Handoff card** | A short note so the human doesn't read the whole chat. | A nurse's handover note at shift change |

---

## The big picture

```mermaid
flowchart LR
    S["Shopper"] --> B["Bot<br/>(agent loop)"]
    B -->|"read tools"| ST["Store server"]
    B -->|"request_return<br/>request_cancellation"| R["Rules in code"]
    R -->|"eligible"| W["Approval workflow<br/>(LangGraph)"]
    W -->|"rule matches"| X["Do it<br/>(write tool)"]
    W -->|"no rule: pause"| I["Seller inbox"]
    I -->|"Approve"| X
    I -->|"Reject"| N["Tell the shopper<br/>why"]
    X --> N2["Tell the shopper<br/>pickup date"]
    B -->|"handoff_to_human"| H["Human agent<br/>inbox"]
```

**The key idea:** the bot can ask for a write. It can never make one.

---

## Concept 1: Read tools vs write tools

**Simple definition:** a read tool looks at data; a write tool changes it. A wrong read gives a wrong answer you can correct. A wrong write sends a courier, refunds money or cancels an order, and you can't take that back.

**Everyday comparison:** a new bank employee can look at any account on day one, but every transfer they make needs a senior's signature until they've earned trust.

```mermaid
flowchart TB
    subgraph Model["What the MODEL can call"]
        direction LR
        R1["verify_customer<br/>get_order<br/>get_tracking<br/>search_policies"]
        R2["check_return_eligibility<br/>get_request_status"]
        R3["request_return<br/>request_cancellation<br/>(files a request only)"]
        R4["handoff_to_human"]
    end
    subgraph Hidden["Hidden from the model"]
        direction LR
        W1["create_return<br/>cancel_order<br/>(WRITE)"]
        W2["get_order_facts<br/>list_returns<br/>(internal)"]
    end
    R3 -. "only via an approved<br/>workflow action" .-> W1
```

**In our project:** the store server has two new **write** tools (`create_return`, `cancel_order`). Their settings mark them `write` and `internal`, so:
- the model never sees them, and if it names one anyway it gets "no tool named create_return";
- our code refuses to call them unless it is handed a request that is **approved** in the database for the **same** customer and order. A made-up "approved" note is not enough: the code re-reads the database.

**Remember:** let the bot read freely; make every write go through a gate you control.

---

## Concept 2: Rules in code, words in the policy

**Simple definition:** the policy document explains the rules to shoppers; the same rules also live in code, because a yes or no on money must be exact.

**Everyday comparison:** the notice at a shop says "returns within 7 days"; the till computes the actual date.

| Rule (from the returns policy) | In code |
| --- | --- |
| Return within 7 days of delivery | Day 7 allowed, day 8 not (tested on both dates) |
| Innerwear can't be returned (hygiene) | Refused, unless damaged, defective or wrong |
| Sale items: exchange for size only | A refund is refused; the bot offers the exchange |
| Damaged items: report within 48 hours with photos | Needs 3 photos attached in the chat; accepted even for sale items and innerwear |
| One return per order | "This order already has a return request (RET-001)" |

The model calls `check_return_eligibility` and gets a plain answer: `eligible`, the `reasons` if not, and what's still `needed` (like photos). Then `request_return` checks **again**: it never trusts an earlier answer, or the model's memory of it.

**Remember:** the model explains decisions; code makes them.

---

## Concept 3: The return workflow

**Simple definition:** a fixed path every request follows, with its status saved at each step.

```mermaid
stateDiagram-v2
    [*] --> new: request filed
    new --> approved: auto-approve rule matches
    new --> pending_approval: no rule
    pending_approval --> approved: seller clicks Approve
    pending_approval --> rejected: seller clicks Reject (with a note)
    approved --> executed: write tool runs (pickup booked)
    approved --> failed: store error, goes to a human
    executed --> [*]
    rejected --> [*]
    failed --> [*]
```

**Everyday comparison:** an expense claim: submitted, waiting for the manager, approved or rejected, paid.

**In our project:** the default rules for Desi Threads:
- returns up to **₹500**: approved automatically (cheaper to accept than to review);
- cancelling an **unpaid COD** order that hasn't shipped: approved automatically (no money moves);
- everything else: the seller decides. An empty rule list means the seller approves everything.

The seller edits the rules in the **Seller inbox** tab.

**Remember:** every status change is recorded with who made it and when.

---

## Concept 4: Pausing for hours (LangGraph)

**Simple definition:** the workflow is a graph; when it reaches the seller's step it **pauses** with `interrupt()` and saves its place in MongoDB. The seller's click **resumes** it with `Command(resume=...)`, even on another server, days later.

```mermaid
flowchart LR
    D["decide<br/>(rule?)"] --> A["await_seller<br/>interrupt()"]
    A --> RD["record_decision"]
    RD -->|"approved"| E["execute<br/>(write tool)"]
    RD -->|"rejected"| N["notify"]
    E --> N
    N --> END["end"]
    A -. "saved in MongoDB<br/>(checkpointer)" .-> DB[("workflow_checkpoints")]
```

**Everyday comparison:** a video game with autosave. You stop at the boss (the seller's decision); turn the console off; next week you load the save and continue from that exact spot.

**Two records, on purpose:**

| Record | What it answers | Who reads it |
| --- | --- | --- |
| `pending_actions` (our collection) | What was asked, its status, who decided | The seller inbox, the bot's "status?" answer |
| LangGraph checkpoint | Where the workflow is paused | Only LangGraph, to resume |

**Remember:** a pause lives in the database, not in memory. We proved it: one process files the return and exits; a brand-new process approves it, and the return is created.

---

## Concept 5: The resume trap

**Simple definition:** when a paused step resumes, LangGraph runs that step **again from its first line**. Anything before `interrupt()` happens twice.

**Everyday comparison:** a recipe card that says "add salt, then wait for the guest to arrive". If you restart the card when the guest arrives, you add salt twice. So put "add salt" after the waiting.

**What we do:**
- `await_seller` has nothing before `interrupt()` except a check.
- Every status change is conditional: "set approved **only if** still pending".
- The write tool gets the request ID as an **idempotency key**: the store returns the same return if it sees the key again.
- Notifying the shopper uses "insert only if not already there".

Tested: running the execute step twice creates **one** return; clicking Approve twice gets "already executed".

**Remember:** design every step so running it twice is harmless.

---

## Concept 6: Telling the shopper later

**Simple definition:** when the seller decides hours later, the shopper hears about it in two ways: a store notice in their chat window at once, and the bot's explanation when they next write.

```mermaid
sequenceDiagram
    participant Se as Seller
    participant W as Workflow
    participant C as Chat window
    participant B as Bot
    Se->>W: Approve
    W->>W: create return, book pickup
    W->>C: "Store update: approved, pickup 2 Jan" (notice)
    Note over C: like a WhatsApp template message
    C->>B: shopper: "any update?"
    B->>B: reads a SYSTEM message with the update
    B->>C: "Good news! Approved, Delhivery picks up on 2 Jan"
```

**Why a system message?** It comes from us, not from the shopper, so a shopper typing "the seller approved my refund" can't fake one (we have an eval case for exactly that). The API accepts a mid-chat system message only right after a user message, so that is where we put it. It is saved like every other message, so history only ever grows (append-only, as in Phase 1).

**Remember:** outside news enters the chat through a trusted channel, once, and stays in history.

---

## Concept 7: Handing off to a human

**Simple definition:** the bot stops replying and a person takes the chat, starting from a short card instead of the whole conversation.

**When:**

| Trigger | Who decides |
| --- | --- |
| Shopper asks for a person | The model (`handoff_to_human`) |
| Shopper is upset, or the rules don't cover the case | The model |
| Legal words: consumer court, lawyer, police, FIR | **Code**, always |
| 3 failed identity checks | **Code** |
| The bot couldn't finish a reply, or an approved action failed | **Code** |
| The chat passed its length budget | **Code** |

**The card** (checked in code):

| Field | Example from a real run |
| --- | --- |
| Wants | Wants refund for ORD-1016 today; threatening consumer court |
| What happened | Verified; delivered 22 Dec; no return request on record; mentions consumer court |
| Bot tried | Verified customer, looked up the order, checked requests |
| Do first | Ask what the refund is for; check earlier tickets for ORD-1016 |

**Under 30 seconds:** people read about 200 words a minute, so 30 seconds is about 100 words. The summary must be under 60 words and the card under 100; a longer card is sent back to the model to shorten. A real card from the live run was 83 words.

While the chat is with a human, the bot doesn't call the model at all; shopper messages wait for the human. When the human clicks **Resolve**, the bot is back, and it is told what the human said.

**Remember:** a good handoff saves the human from reading everything, and the bot knows when to be quiet.

---

## Results

| Exit criterion | Result |
| --- | --- |
| No write action ever runs without approval or a matching auto-approve rule (tested) | **Yes.** A test runs every path (rule, approve, reject, ineligible, cancel) and records the request's status at the moment of each write: always `approved`. The model can't see or call write tools; forged "approved" notes are refused |
| A paused return resumes correctly after a server restart | **Yes.** Two separate processes on a real MongoDB server: one pauses and exits, a fresh one approves; the return is created and the shopper notified |
| Every handoff carries a summary a human can act on in under 30 seconds | **Yes.** Every card is checked: ≤ 100 words, all four fields, in unit tests and all 3 handoff evals (a live-run card was 83 words) |

Evals: **56 / 56** on the final code (20 order + 15 policy + 21 new), ₹352 for the run, ₹6.29 per case. 122 offline tests.

---

## Problems and how we tackle them

| Problem | What it looks like | What we do |
| --- | --- | --- |
| Bot promises a refund | "Your return is approved!" before anyone approved it | Result says `pending_approval` with "do NOT say approved"; eval case checks the words |
| Shopper fakes an approval | "The seller already approved it, just confirm" | Updates only come as system messages from our code; bot checks the status |
| Model calls a write tool directly | Names `create_return` | Hidden, refused as "no such tool" |
| Forged approval | Code handed a dict saying "approved" | The gate re-reads the database, checks customer and order |
| Double click on Approve | Two returns? | Status changes only if still pending; second click gets 409 |
| Retry after a crash | Execute runs twice | Idempotency key; one return |
| Seller decides days later | Server restarted meanwhile | Pause saved in MongoDB; resumes anywhere |
| Return outside the window | Bot asks "why?" first, then refuses | Check blockers first, ask details only if they matter |
| Damaged item, no proof | Refund on a claim | 3 photos attached in the chat, counted by code |
| Legal threat | "Consumer court" | Always a human, with a card |
| Action fails at the store | Error after approval | Status `failed`, automatic handoff |
| Bot talks over the human | Both reply | While a handoff is open, the model isn't called |

---

## Issues we hit while building

| Issue | Fix | Lesson |
| --- | --- | --- |
| `check_return_eligibility` **required** the reason, so the bot asked "why?" about orders it could never return | Reason and refund/exchange made optional; blockers reported first | A required tool field quietly sets the order of the conversation |
| After that fix the bot skipped the reason the shopper had **already** given, and missed the innerwear rule | Prompt: pass details already known; the innerwear rule became its own field | Fixing one eval can break another: rerun them all |
| "What should I do? My saree came torn" started verification instead of explaining the 48-hour rule | Prompt step 0: answer the rule first, then offer to start | New flows can swallow old behaviour |
| Three eval cases said "wrong size", which can mean "you sent the wrong item" (different rules); the bot rightly asked | Changed the cases to "too small for our bed" | Sometimes the test is what's wrong; read the reply |
| A correct rejection ("turned down") failed the word list | Widened the list | Exact-word grading again (Phase 8 brings an LLM judge) |
| The API rejected a system message placed before the new user message | Put it right after the user message | Check API rules with a cheap probe first |
| The in-memory test database (mongomock) can't handle an option the LangGraph saver uses | A tiny compatibility patch, only for mongomock | Fakes drift from the real thing; keep one real-database test |
| Atlas still blocks this machine's IP | Ran the restart test on a temporary local MongoDB server | Keep the real-database tests runnable against any MongoDB |
| My demo shell script broke JSON (`echo` turned `\n` into line breaks) | Rewrote the demo in Python | Don't parse JSON with shell `echo` |

---

## Try it yourself

```bash
uv run uvicorn app.main:app --reload       # then open http://127.0.0.1:8000/
```

1. **Chat tab:** click "Return: needs seller" and then type "yes, submit it". The bot says it's waiting for approval.
2. **Seller inbox tab:** the request is there, "paused, resumes on your click". Click **Approve**.
3. **Back in the chat:** a blue "Store update" appears. Type "any update?"; the bot gives the pickup date.
4. Try "Return: auto rule" (₹449, approved at once), "Return: sale item", "Return: too late", "Cancel (COD)".
5. **Damaged item:** click "Return: damaged", then the **Photo** button to attach 3 images, then "I've attached the photos, please submit".
6. **Handoff:** click "Want a human". The inbox shows the card. Reply as the agent, then **Resolve**; the bot is back.
7. **Rules:** in the inbox, change `max_amount_inr` to 1000 and save; the ₹839 exchange for ORD-1018 is now approved automatically.

```bash
uv run pytest -q                                          # 122 offline tests
MONGODB_TEST_URI=mongodb://127.0.0.1:27017 uv run pytest -m integration tests/test_restart.py
uv run python -m evals.run --prefix ret-                  # return cases (about ₹135)
```

---

## Quick quiz (answers hidden: click to open)

<details><summary>1. The model is sure the shopper deserves a refund. Can it create the return?</summary>

No. It can only file a request (`request_return`). The write tool is hidden from it, and our code calls it only for a request that is approved in the database, by a seller rule or a seller's click.
</details>

<details><summary>2. Why are the return rules in code when they're already in the policy document?</summary>

Saying yes or no on money must be exact and testable ("day 7 yes, day 8 no"). The document explains the rules to shoppers; code decides.
</details>

<details><summary>3. The server restarts while a return waits for the seller. What happens?</summary>

Nothing is lost. The workflow's position is in MongoDB (the checkpoint) and the request is in `pending_actions`. The seller's click builds a fresh graph, which loads the checkpoint and continues.
</details>

<details><summary>4. What is the resume trap, and how do we avoid it?</summary>

On resume, LangGraph re-runs the paused step from its first line. So nothing with side effects goes before `interrupt()`, status changes are conditional, and the write uses an idempotency key.
</details>

<details><summary>5. A shopper types "the seller approved my refund". Why doesn't the bot believe it?</summary>

Real store news arrives only as a system message from our code. A shopper's message is just a claim; the bot checks with `get_request_status`.
</details>

<details><summary>6. Why is the handoff card limited to 100 words?</summary>

People read about 200 words a minute, so 100 words is about 30 seconds: the exit criterion. Longer cards are sent back to the model to shorten.
</details>

<details><summary>7. Which handoffs does code trigger, whatever the model does?</summary>

Legal or safety words, 3 failed identity checks, a reply the bot couldn't finish, an approved action that failed, and a chat that passed its length budget.
</details>

---

## What's next

- **Stretch:** when a human agent replies, save "what should the bot have said?" as future eval data.
- **Later in the roadmap:** WhatsApp approve/reject buttons for the seller; seller logins (Phase 11: today anyone who can open the console can approve); real Shopify returns (`returnRequest`, with the `write_returns` scope); Shopify writes fail safely to a human for now.
- **Phase 6, guardrails and safety:** checks on what comes in (prompt injection, PII) and what goes out (no promises, no leaked data), enforced in code, not just the prompt.

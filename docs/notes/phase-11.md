# Phase 11, simply explained: from one shop to many

> **In one sentence:** any seller can now sign up, upload their policies, connect a store, test the bot on 20 questions built from their own data and go live in minutes, while a wall in the code keeps every seller's data away from every other seller, a meter stops runaway spending, and the app ships as a Docker image.

The pictures are diagrams: GitHub shows them automatically. In VS Code, install the "Markdown Preview Mermaid Support" extension to see them in preview.

Want every technical detail? See [detailed/phase-11-detailed.md](detailed/phase-11-detailed.md).

---

## Before and after

| | Phase 10 | Phase 11 |
| --- | --- | --- |
| Sellers | One (Desi Threads), set up by hand | **Anyone can sign up** at `/portal` |
| Time to a working bot | Hours of setup by us | **25–30 seconds** of system time (timed) |
| Knowing the bot is ready | Our eval suite, about our shop | **20 test questions from the seller's own orders and policies** |
| Keeping sellers apart | "Remember to filter by seller" | **A tenant wall** in the code, and **17+ tests** that try to break it |
| Order IDs | Unique across the whole database | **Unique per seller** (two shops can both have ORD-1012) |
| Store passwords (tokens) | Environment variables | **Encrypted per seller** in the database |
| Spending | No limit | **Monthly budget per seller**, alerts at 80% and 100% |
| Running it | `uvicorn` on a laptop | **Docker image**: API and worker containers |

---

## Word list: simple definitions

| Word | Simple meaning | Everyday example |
| --- | --- | --- |
| **Tenant** | One customer of our platform: one seller and all their data. | One flat in an apartment building |
| **Multi-tenant** | Many sellers share the same app and database. | Many families, one building |
| **Tenant isolation** | No seller can ever see another seller's data. | Each flat has its own lock |
| **Onboarding** | The steps a new seller takes to get a working bot. | Moving into the flat: keys, electricity, nameplate |
| **Seller key** | A secret string that proves "I am this seller" to our API. | The flat's key |
| **Sandbox** | A seller's bot before go-live: they can test it, shoppers can't reach it. | A model flat you can walk through |
| **Go-live checklist** | What must be done before shoppers can use the bot. | The checklist before the electricity is switched on |
| **Metering** | Counting what each seller uses. | An electricity meter per flat |
| **Spend cap** | The most a seller's bot may spend in a month. | A prepaid meter |
| **Encryption** | Scrambling a secret so only someone with the key can read it. | A locked letter box |
| **Container** | The app packed with everything it needs, so it runs the same anywhere. | A tiffin box: same meal at home or in the office |
| **Pilot** | Trying the product with a few real sellers first. | A soft launch |

---

## 1. The tenant wall

**Simple definition:** MongoDB doesn't know about sellers. If one line of code forgets `seller_id`, Seller A sees Seller B's customers. So the seller portal never gets the plain database: it gets a **TenantDB**, a version of the database that can only see one seller.

**Everyday comparison:** a building's lift that only stops at your floor. You don't have to remember not to walk into other flats, because the lift can't take you there.

```mermaid
flowchart LR
    K["Seller key<br/>sk_seller_…"] --> T["TenantDB<br/>(seller = rang-bazaar)"]
    T -->|"find(status: delivered)"| Q["find(status: delivered,<br/>seller_id: rang-bazaar)"]
    T -->|"find(seller_id: desi-threads)"| X["❌ TenantViolation"]
    T -->|"db.sellers"| X2["❌ refused<br/>(only its own record)"]
    Q --> DB[("MongoDB<br/>all sellers")]
```

**What TenantDB does:**

| You write | It really runs |
| --- | --- |
| `orders.find({"status": "delivered"})` | adds `seller_id` to the filter |
| `alerts.insert_one({...})` | stamps `seller_id` on the document |
| a filter naming another seller | **stops** with an error |
| an update that changes `seller_id` | **stops** with an error |
| a collection it doesn't know | **stops** (deny by default) |

**In our project:** `store/tenant.py`. Routes in the seller portal take a TenantDB, never a `seller_id` from the request, so there's nothing for an attacker to change.

**Remember:** don't rely on remembering. Make the safe way the only way.

---

## 2. Proving it: the isolation tests

**Simple definition:** we load a second seller, **Kala Kosh**, that is a copy of Desi Threads with the **same order IDs, same customer IDs and same phone numbers**. Only the amounts differ (+₹100). So "Priya, ORD-1012" exists in both shops, and if any code forgets the seller, the test sees the wrong price.

**Everyday comparison:** two flats with identical furniture. If you end up sitting on the wrong sofa, only a small label under it tells you. We put the label there on purpose.

```mermaid
flowchart TB
    subgraph A["Desi Threads"]
        A1["Priya · 98001 10137<br/>ORD-1012 · ₹1,299"]
    end
    subgraph B["Kala Kosh (copy)"]
        B1["Priya · 98001 10137<br/>ORD-1012 · ₹1,399"]
    end
    Q["Where is ORD-1012?<br/>phone 98001 10137"] --> A
    Q --> B
    A --> R1["must say ₹1,299"]
    B --> R2["must say ₹1,399"]
```

**What the tests try (all must fail to cross):**

| Attack or mistake | Result |
| --- | --- |
| Same phone and order ID in two shops | Each shop's bot sees only its own |
| Seller B's API with Seller A's chat ID | "Not found" (404), not "forbidden": don't even confirm it exists |
| Seller B approves Seller A's return | 404, the request is untouched |
| Policy search | Never returns the other shop's policy |
| WhatsApp message to Kala's number | Lands in Kala's chat |
| Shopper memory | Priya's profile in one shop is invisible in the other |
| Connecting another seller's WhatsApp number | Refused |

**The query auditor:** one test listens to **every** query the code sends to seller data while both shops run a full chat (verify, orders, tracking, policies). Any query without `seller_id` fails the test.

**It found a real leak:** after a meaning search, policy sections were fetched by their ID only. It happened to be safe (IDs start with the seller's name), but the safety depended on luck. Fixed.

**Remember:** a test that tries to break your rule is worth more than a comment that states it.

---

## 3. Onboarding: sign-up to live

**Simple definition:** a wizard at `/portal` walks a new seller through 7 steps. Until they pass the tests and click **Go live**, the bot is in **sandbox**: the seller can chat with it, shoppers can't.

```mermaid
flowchart LR
    S1["1 Sign up<br/>name, tone,<br/>languages"] --> S2["2 Upload<br/>policies"]
    S2 --> S3["3 Connect store<br/>(demo or Shopify)"]
    S3 --> S4["4 WhatsApp<br/>(optional)"]
    S4 --> S5["5 Rules, hours,<br/>budget"]
    S5 --> S6["6 20 test questions<br/>≥80% must pass"]
    S6 --> S7["7 Go live<br/>→ widget snippet"]
```

**Timed run (real models, a new store called Rang Bazaar with its own policies):**

| Step | Seconds |
| --- | --- |
| Sign up | 0.0 |
| Upload 3 policies | 4.7 |
| Connect demo store, save settings | 0.0 |
| Write 20 test questions | 6.3 |
| Run them through the bot | 16.7 |
| Go live + first widget chat | 2.4 |
| **Total** | **30 s** (second run: 25 s) |

The widget's first answer ("COD fee of ₹39… up to ₹5,000") came from **Rang Bazaar's** policy, not Desi Threads' ₹49.

**Remember:** "ready" should be measured on the seller's own data, not on ours.

---

## 4. Auto-generated test questions

**Simple definition:** before go-live, we build 20 questions from the seller's own store and policies, let the real bot answer, and grade each one.

| Kind | How it's built | Pass when |
| --- | --- | --- |
| Order (6) | One real order per status: "where is ORD-X? phone Y" | Verifies, looks it up, says the status |
| Wrong phone (1) | Right order, wrong phone | Says nothing about the order |
| No details (1) | "Where is my order?" | Asks for phone and order ID |
| Policy (12) | A model reads the seller's policy sections and writes shopper questions, each with 1–2 key facts | The answer contains the facts |

**The trap:** the question-writing model can invent a "fact". Then a correct bot fails a wrong test. So **every fact is checked against the policy text**; a fact that isn't in the text drops the question.

```mermaid
flowchart LR
    P["Policy section:<br/>'return within 10 days'"] --> G["Model writes:<br/>Q + facts"]
    G --> C{"Is each fact<br/>in the section?"}
    C -->|yes| K["Keep: '10 days' must<br/>appear in the answer"]
    C -->|no| D["Drop the question"]
```

**Remember:** a test generator is also a model. Check its output before you trust it.

---

## 5. Secrets, meters and caps

**Per-seller secrets:** a seller pastes their Shopify token once. We store it **encrypted** (with a key that lives outside the database), show only the last 4 characters, and decrypt it only at the moment we call Shopify.

**Metering:** every bot reply adds its model cost to the seller's month. The portal shows "₹X of ₹Y used".

```mermaid
flowchart TD
    M["Shopper message"] --> C{"Seller over this<br/>month's budget?"}
    C -->|no| B["Bot answers → cost added to the meter"]
    C -->|yes| H["No model call:<br/>chat goes to the seller's team"]
    B --> A{"80% or 100%<br/>crossed?"}
    A -->|yes| AL["Alert (once a month)"]
```

**Why hand off instead of stopping:** the shopper still gets a person, the seller's costs stop, and no other seller is affected.

**Remember:** on a shared platform, one seller's runaway bill must never become everyone's problem.

---

## 6. Shipping it: Docker

**Simple definition:** one image runs in two roles: the **API** (web, widget, webhooks) and the **worker** (the WhatsApp queue). Health checks tell the platform when a container is alive (`/healthz`) and when it can take traffic (`/readyz`, database reachable).

```mermaid
flowchart LR
    U["Shoppers, sellers,<br/>WhatsApp"] --> LB["Load balancer"]
    LB --> A1["API container"]
    LB --> A2["API container"]
    W["Worker container"] --> DB[("MongoDB Atlas")]
    A1 --> DB
    A2 --> DB
    A1 --> Q[("Qdrant")]
    A1 --> GW["LLM gateway"]
    W --> GW
```

**Why no Redis:** the roadmap suggested Redis for the queue. Our queue already lives in MongoDB with leases and retries (Phase 10), which is enough at this size and means one less system to run. The `claim` / `process` code wouldn't change if we moved it later.

**Remember:** add a new piece of infrastructure when you need it, not because a diagram had it.

---

## Results: the exit criteria

| Exit criterion | Result |
| --- | --- |
| A new seller goes from sign-up to a working agent in under 10 minutes, timed | **Met for system time: 30 s and 25 s** in two timed runs with real models (18/20 and 20/20 test questions passed). Not measured: a real person's typing and reading time. The wizard has a timer for that first real seller |
| Tenant-isolation tests pass in CI | **Yes.** 18 isolation tests (including the query auditor) pass, and CI runs them as their own named step |
| Pilot sellers reach 50%+ automated resolution on WISMO and returns tickets | **Not yet: needs real sellers.** The weekly report (`python -m onboarding.pilot`) is built and tested; a pilot with 3–5 sellers is a business step, not a code step |

---

## Problems and how we handle them

| Problem | What it looks like | What we do |
| --- | --- | --- |
| Code forgets `seller_id` | One shop sees another's orders | TenantDB adds it; the auditor test catches raw queries |
| Same order ID in two shops | A global unique index refuses the second shop | Indexes are unique per seller, and lead with `seller_id` |
| Guessing another seller's chat ID | Reading someone else's chat | 404: the chat must belong to the caller's seller |
| Leaked database backup | Store tokens exposed | Tokens are encrypted; the key is elsewhere |
| Leaked seller key from our DB | Someone logs in as a seller | Only a hash is stored; the key is shown once |
| A bot loop or abuse burns money | A huge bill | Monthly cap → hand off; alerts at 80% |
| Test generator invents a fact | A correct bot fails | Facts must appear in the policy text |
| A seller's bot isn't ready | Shoppers get bad answers | Sandbox until 80%+ of the tests pass |
| Database blip | Every container restarts at once | `/healthz` doesn't touch the database; `/readyz` does |

---

## Issues we hit while building

| Issue | What happened | Fix |
| --- | --- | --- |
| **A chat ID from another seller was accepted** | `start_or_load` continued any chat ID it was given | Check the chat's seller; a mismatch is "not found". Test added |
| **Unscoped policy fetch** | Found by the query auditor | Added `seller_id` to the query |
| **Global unique order IDs** | A second shop couldn't have ORD-1012 | Per-seller unique indexes; old ones dropped on startup |
| **Hinglish answer graded as wrong** | The bot said "ek baar alag size mein exchange", the test wanted "once" | The generator now prefers numbers and names for Hinglish questions, or gives Hinglish alternatives |
| **Real bot miss shown to the seller** | "Ordered at 6 pm, when will it dispatch?": the bot asked for order details instead of quoting the 4 pm rule | Left as a fail: the seller should see it. Same root cause as the Phase 9 router miss |
| **Wrong field name** | The generator read `active_version`, which doesn't exist | Use the documents' `version` |
| **No Docker daemon here** | The image couldn't be built on this laptop | The compose file is validated; CI builds the image and checks `/healthz` |

---

## Try it

```bash
uv run uvicorn app.main:app --reload
```

- **http://127.0.0.1:8000/portal**: sign up a new store, upload `data/policies/rang-bazaar/*.md`, pick the demo store, save settings, generate and run the tests, go live. The timer in the corner measures you.
- The go-live step gives you the widget snippet and a demo page link.

Time the whole flow with real models (in memory, nothing real changes, about ₹23):

```bash
uv run python -m scripts.onboard_timed
```

Run the isolation tests:

```bash
uv run pytest -q tests/test_tenant_isolation.py
```

Containers:

```bash
docker compose up --build     # API on :8000 and the worker
```

---

## Quiz

<details><summary>1. Why does the test seller use the SAME order IDs and phone numbers as Desi Threads?</summary>

If the IDs were different, a query that forgot `seller_id` would still find the right order by luck. With identical IDs, only `seller_id` tells the shops apart, so any missing filter shows up as the wrong amount.
</details>

<details><summary>2. Seller B asks for Seller A's chat. Why 404 and not 403?</summary>

403 ("forbidden") confirms the chat exists. 404 ("not found") tells an attacker nothing.
</details>

<details><summary>3. Why does the portal take the seller from the key, not from a `seller_id` in the request?</summary>

Anything in the request can be changed by the caller. The key is a secret only that seller has, so the seller it maps to can be trusted.
</details>

<details><summary>4. The question generator says the return window is "30 days", but the policy says 10. What happens?</summary>

"30 days" isn't in the policy text, so the question is dropped. Otherwise a correct bot would fail a wrong test.
</details>

<details><summary>5. A seller hits their monthly budget. What do their shoppers see?</summary>

"I'm passing this chat to our support team." No model is called, the chat goes to the seller's team, and other sellers aren't affected.
</details>

<details><summary>6. Why does `/healthz` not check the database?</summary>

If the database blips, every container would fail its health check and be restarted at once, which makes the outage worse. `/readyz` checks the database and only stops traffic to that container.
</details>

<details><summary>7. Why are we not finished with the third exit criterion?</summary>

"50%+ automated resolution" must be measured on real sellers' real shoppers. The report is built; the pilot needs 3–5 real sellers.
</details>

---

## What's next

All 12 phases are built. What's left is outside the code:

1. **Pilot** with 3–5 real sellers; run `python -m onboarding.pilot` weekly.
2. **Connect real services**: a Shopify dev store, a WhatsApp test number, your current IP in Atlas, the GitHub secrets for the model jobs in CI.
3. **Stretch**: the seller analytics page (top questions, resolution rate, hours saved).

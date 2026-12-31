# Phase 3, simply explained: answering from the shop's own rulebook (RAG)

> **In one sentence:** the shop uploads its policy documents; we cut them into sections, turn each section into a "meaning fingerprint", and when a shopper asks a rules question, the agent looks up the closest sections and answers only from them, citing the section, or says "I'm not sure" if the rulebook doesn't cover it.

The pictures are diagrams: GitHub shows them automatically. In VS Code, install the "Markdown Preview Mermaid Support" extension to see them in preview.

Want every technical detail? See [detailed/phase-3-detailed.md](detailed/phase-3-detailed.md).

---

## Before and after

| | Phase 2 | Phase 3 |
| --- | --- | --- |
| "Can I return a sale item?" | "A teammate will confirm" | "Sale items can't be returned; you can exchange once for size (Returns policy: Items that cannot be returned)" |
| "Do you ship to Dubai?" | "A teammate will confirm" | "I couldn't find anything about that in our policies. Shall I connect you with the team?" |
| Where rules come from | Nowhere | The shop's own uploaded documents |
| Uploading a new policy | Not possible | Console upload (.md, .txt, .pdf, .docx); same file name replaces the old one |
| Tools | 4 | 5 (new: `search_policies`) |
| Eval cases | 20 | 35 (15 policy questions), plus a 34-question search test |

---

## Word list: simple definitions

| Word | Simple meaning | Everyday example |
| --- | --- | --- |
| **RAG** (retrieval-augmented generation) | Look up the relevant pages first, then answer from them. | An open-book exam |
| **Chunk** | One small piece of a document that we store and search: here, one section. | One page of a rulebook |
| **Chunking** | Cutting documents into chunks. | Putting dividers into a binder |
| **Embedding** | A list of 1,536 numbers describing what a text *means*. | A fingerprint of meaning |
| **Vector** | That list of numbers. | GPS coordinates on a "map of meaning" |
| **Cosine similarity** | How close two meanings are: 1 = same, 0 = unrelated. | How close two pins are on the map |
| **Vector search** | Find chunks whose meaning is closest to the question. | "Find me pages *about* returns" |
| **Keyword search (BM25)** | Find chunks that share the question's *words*, rare words counting more. | Ctrl+F, but smarter |
| **Hybrid search** | Run both and merge the lists. | Asking two librarians and combining their picks |
| **RRF** (reciprocal rank fusion) | A simple way to merge two ranked lists: being near the top of either list scores well. | Combining two judges' rankings |
| **Top-k** | How many results we hand the model (we use 5). | "Give me your 5 best pages" |
| **Recall@5** | Out of all test questions, how often the right section is in the top 5. | How often the right page is in the pile you were handed |
| **Grounding** | Answering only from the retrieved text. | "Show me where it says that" |
| **Citation** | Naming the section the answer came from. | "Page 12, paragraph 3" |
| **Vector database** | A database built for fast "nearest meaning" search: Qdrant for us. | A library with a meaning-based catalogue |

---

## The big picture

```mermaid
flowchart LR
    subgraph Upload["When the shop uploads a policy (once)"]
        F["returns.md / .pdf / .docx"] --> P["Read the text"] --> C["Cut into sections"] --> E["Make a meaning<br/>fingerprint per section"]
        E --> Q[("Qdrant<br/>fingerprints")]
        C --> M[("MongoDB<br/>section text")]
    end
    subgraph Ask["When a shopper asks (every time)"]
        S["'Can I return a sale item?'"] --> T["Agent calls<br/>search_policies"]
        T --> V["Closest meanings<br/>(Qdrant)"]
        T --> K["Matching words<br/>(Atlas Search)"]
        V --> R["Merge: top 5 sections"]
        K --> R
        R --> A["Agent answers ONLY from these,<br/>and cites the section"]
    end
    Q -.-> V
    M -.-> K
```

---

## Concept 1: RAG is an open-book exam

**Simple definition:** instead of hoping the model knows the shop's rules (it can't: every shop is different), we **find** the right pages and **hand them** to the model with the question.

```mermaid
sequenceDiagram
    autonumber
    participant S as Shopper
    participant A as Agent
    participant T as search_policies
    S->>A: Can I pay cash on delivery for a ₹6,500 saree?
    A->>T: search_policies("COD for a 6500 rupee order")
    T-->>A: 5 sections, best first: "COD Policy > Availability: ₹299 to ₹5,000..."
    A-->>S: Sorry, COD only works up to ₹5,000, so this one must be paid online (COD Policy: Availability).
```

**Why not just let Claude answer?** It would give a *typical* answer ("most shops allow 7 to 30 days"). Typical is wrong for a specific shop. Worse, it sounds confident.

**Remember:** the model brings the language skills; the documents bring the facts.

---

## Concept 2: Chunking, putting dividers in the binder

**Simple definition:** we cut each document into pieces small enough to search precisely, but big enough to make sense alone.

Policy documents are already organised by heading, and each heading answers one kind of question. So **one section = one chunk**:

```
returns.md
├── Return window                     → chunk 1: "within 7 days of delivery..."
├── Items that cannot be returned     → chunk 2: "innerwear, sale items, ..."
├── Damaged, defective or wrong item  → chunk 3: "report within 48 hours..."
└── ...                                 (9 chunks)
```

We tried the alternative (cut every 800 characters, the common default). It made 4 chunks, each mixing several sections, so the agent couldn't say *which* rule it used:

| Method | Chunks for returns.md | Can cite a section? |
| --- | --- | --- |
| **By heading (ours)** | 9, one per section | Yes |
| Fixed 800 characters | 4, each mixing sections | No |

Two extra touches:
- Every chunk is stored with its **label**: "Returns Policy > Return window". On its own, "7 days" is ambiguous; with the label, it isn't.
- A section longer than 180 words is split by paragraph, with one paragraph of **overlap**, so a sentence that says "this" still has its context. PDFs with no headings are cut into 180-word windows.

**Remember:** chunk along the document's natural seams, and keep the label with the chunk.

---

## Concept 3: Embeddings, fingerprints of meaning

**Simple definition:** an embedding model turns any text into 1,536 numbers. Texts that **mean** similar things get similar numbers, even with no words in common.

```mermaid
flowchart LR
    A["'can I send it back?'"] --> E1["[0.12, -0.40, 0.88, ...]"]
    B["'Return window: within 7 days'"] --> E2["[0.10, -0.38, 0.91, ...]"]
    C["'COD handling fee ₹49'"] --> E3["[-0.70, 0.22, 0.05, ...]"]
    E1 -.->|"close: similar meaning"| E2
    E1 -.->|"far apart"| E3
```

Think of a huge map where every text is a pin. "Send it back" and "Return window" land next to each other; "COD fee" is in another neighbourhood. **Vector search** = "find the pins nearest to the question's pin". The closeness score is called **cosine similarity** (1 = same direction, 0 = unrelated).

**A real example:** "How long does delivery take to **Guwahati**?" The word Guwahati is nowhere in the policy. Vector search still found "Delivery time", because the model knows Guwahati is in the North-East, and that row says "North-East states: 7 to 10 working days".

**What embeddings are bad at:**

| Weakness | Example |
| --- | --- |
| Exact numbers and codes | "₹49" and "₹79" look almost the same as meanings |
| Negation | "can return" and "cannot return" are near neighbours |
| Rare names | Courier names, AWB numbers |

That's why we also use keyword search (next concept).

We use `text-embedding-3-small` through the company gateway (Anthropic doesn't make embedding models). Embedding all 3 policies cost a fraction of a paisa, and every result is cached on disk, so re-running costs nothing.

---

## Concept 4: Hybrid search, two librarians

**Simple definition:** one librarian finds pages that **mean** the same thing (vector), another finds pages with the same **words** (keyword). We merge their lists.

```mermaid
flowchart TB
    Q["'why was I charged ₹79?'"] --> V["Vector librarian<br/>(meaning)"]
    Q --> K["Keyword librarian<br/>(exact words, BM25)"]
    V --> L1["Its ranked list<br/>(top 20)"]
    K --> L2["Its ranked list<br/>(top 20)"]
    L1 --> RRF["RRF merge:<br/>score = 1/(60 + rank) from each list<br/>(keyword votes count half)"]
    L2 --> RRF
    RRF --> TOP["Top 5 sections → the agent"]
```

**RRF in one line:** a section ranked 1st by a librarian gets 1/61 points, 2nd gets 1/62, and so on; add up both librarians' points. Sections that **both** rank highly win. We don't need to compare their raw scores, which are on different scales.

**Remember:** meaning search handles paraphrases; word search handles exact terms. Together they cover each other's blind spots.

---

## Concept 5: Measuring search, the recall@5 test

**Simple definition:** 34 shopper-style questions, each with the section that should answer it. **Recall@5** = how often that section is in the top 5 results (the 5 we hand the agent).

The questions are written the way shoppers write ("wrong product aaya hai, kya karu?", "my tracking link shows nothing yet"), not copied from the headings, or the test would be too easy.

**Final results on the real stack (Qdrant + Atlas Search):**

```mermaid
%%{init: {"themeVariables": {"xyChart": {"plotColorPalette": "#b4441f"}}}}%%
xychart-beta
    title "Recall@5 by search mode (34 questions, real stack)"
    x-axis ["Keyword only", "Vector only", "Hybrid"]
    y-axis "Recall@5" 0 --> 1
    bar [0.88, 1.00, 1.00]
```

| Mode | Recall@1 | Recall@3 | Recall@5 |
| --- | --- | --- | --- |
| Keyword only | 0.74 | 0.88 | 0.88 |
| Vector only | 0.82 | 0.97 | 1.00 |
| **Hybrid (what the agent uses)** | 0.79 | **1.00** | **1.00** |

Target was 0.9. **Passed.**

**How we got there: measuring changed our minds three times**

| Step | Hybrid recall@5 | What we learned |
| --- | --- | --- |
| First run | 0.80 | Two "misses" were a typo in **our test file** (commas inside a section name split it in two) |
| Fixed the test, added word stemming | 0.97 | Keyword search couldn't match "refund" with "refunded": stemming (cutting words to their root) fixed most of it |
| Keyword votes count half | 1.00 | Keyword alone was much weaker, so it shouldn't vote equally |
| On Atlas: vector looked better than hybrid | 0.94 | We almost switched to vector-only... |
| Found the Atlas keyword index was missing its English setting | **1.00** | The "vector wins" result was a **configuration bug**, not a real finding |

**Remember:** a surprising number is a reason to look for a bug, not to change the design.

---

## Concept 6: Grounding, "show me where it says that"

**Simple definition:** the agent may only answer rules questions from the sections it retrieved, must cite the section, and must say "I'm not sure" when the sections don't answer it.

```mermaid
flowchart TB
    Q["Policy question"] --> S["search_policies"]
    S --> D{"Do the 5 sections<br/>clearly answer it?"}
    D -->|"Yes"| A["Answer with the policy's exact numbers<br/>+ cite: (Returns policy: Return window)"]
    D -->|"No"| N["'I couldn't find that in our policies.<br/>Shall I connect you with the team?'"]
```

Real answers from the test run:

| Shopper | Agent |
| --- | --- |
| "Can I return something I bought in the sale?" | "Items marked 'Sale' can't be returned. You can exchange them once, for a different size only (Returns and Exchange Policy: Items that cannot be returned)." |
| "How long does delivery take to Guwahati?" | "Guwahati is in Assam, one of the North-East states. Delivery takes 7 to 10 working days after dispatch (Shipping Policy: Delivery time)." |
| "Can I return my order ORD-1015?" (after verifying) | "Delivered 30 Dec... you can return within 7 days of delivery, so your window runs until 6 Jan 2027 (Returns policy: Return window)." |
| "Can I pick up my order from your shop in Jaipur?" | "I couldn't find anything in our policies about picking up from a shop, so I can't confirm that. Shall I connect you with our support team?" |

The last two show the agent **combining** tools (order lookup + policy) and **admitting** a gap. All 5 "not in the policy" questions (Dubai shipping, gift wrap, EMI, loyalty points, store pickup) got "not sure + offer a person". **None invented an answer.**

---

## Concept 7: Replacing a policy safely

**Simple definition:** when the shop re-uploads `returns.md`, shoppers must never get the old rule, and never get *nothing* while the switch happens.

**The problem we hit:** search engines update a few seconds **after** you save. Our first version deleted the old chunks right away. We tested it live: for a few seconds, "how many days to return?" found the **Cancellation** section instead, because the new chunks weren't searchable yet and the old ones were gone.

**The fix: four steps, like changing a shop sign:**

```mermaid
flowchart LR
    A["1. Store the new version<br/>(hidden: not active yet)"] --> B["2. Wait until search<br/>can find all of it"]
    B --> C["3. Switch: mark the new<br/>version as active"]
    C --> D["4. Delete the old version"]
```

Every search only reads the **active** version. So a shopper sees the old sign, then the new sign, never a blank wall.

**Live test:** before = "7 days", re-upload with "10 days" (took about 10 seconds including the wait), immediately after = "10 days", zero chunks still saying 7 days, old vectors gone from Qdrant too. Uploading the **same** file again does nothing (we compare a fingerprint of the content).

---

## Concept 8: Where things are stored

```mermaid
flowchart TB
    subgraph Mongo["MongoDB Atlas (source of truth)"]
        PD["policy_docs<br/>one per document:<br/>title, ACTIVE version, chunk count"]
        PC["policy_chunks<br/>one per section:<br/>text, section, version, seller"]
        TI["Atlas Search index<br/>(keyword half)"]
        PC --- TI
    end
    subgraph QD["Qdrant Cloud"]
        QP["seller_policy_chunks<br/>one point per chunk:<br/>vector + seller, doc, version"]
    end
    PC <-->|"same chunk_id"| QP
```

**Why two databases?** Qdrant is built for "find the nearest meaning". MongoDB keeps the text, the versions and everything else. There's also a practical reason: Atlas's free tier allows only **3 search indexes** in total, and we hit that limit. With vectors in Qdrant, Atlas needs just one (keywords).

**Every search is filtered by shop** (`seller_id`) in both databases, so one shop's rules can never answer another shop's customers. A unit test checks this.

---

## Concept 9: When RAG is overkill

All three Desi Threads policies together are **1,073 words** (about 1,500 tokens). We could simply paste all of them into the system prompt.

| | Paste everything into the prompt | RAG (what we built) |
| --- | --- | --- |
| Tokens per model call | +1,500 on **every** call, even "where is my order?" | +about 800, only on policy questions |
| Simplicity | Very simple | Upload pipeline, two databases, an eval |
| Works for a 50-page policy pack | No: too big and too costly | Yes |
| Citations | Possible | Built in |

For one small shop, pasting would work. We built RAG because the product is for **many** shops, some with long documents, and because it's the skill to learn. Prompt caching (still open from Phase 1) would make pasting much cheaper, so it's worth measuring both later.

**Remember:** RAG is a tool for "too much to paste". Check the size first.

---

## Results

| Exit criterion | Result |
| --- | --- |
| Recall@5 ≥ 0.9 on the retrieval eval | **1.00** (real stack), 1.00 (in-memory test store) |
| Says "not sure" and offers a person on every uncovered question | **5 of 5** |
| Re-uploading replaces old chunks | Yes: live test on Atlas + Qdrant, plus unit and integration tests |

Main eval: **35 of 35** with our loop (20 order cases + 15 policy cases); LangChain **15 of 15** on the policy cases.

---

## Problems and how we tackle them

| Problem | What it looks like | What we do |
| --- | --- | --- |
| Question not covered by the policy | "Do you ship to Dubai?" | "I couldn't find that; shall I connect you with the team?" Never guess |
| Shopper's words differ from the policy's | "send it back" vs "Return window" | Vector search matches meaning |
| Exact terms | "₹79", "RTO", "Shadowfax" | Keyword search half of hybrid |
| City not named in the policy | "Guwahati" | Vector search finds the North-East row; the model connects them |
| Hinglish question | "address galat daal diya" | Embeddings handle mixed language; the eval includes it |
| Policy + order question | "Can I return ORD-1015?" | Verify, look up the order, search the policy, apply it to the dates |
| Policy re-uploaded | Old rule must disappear | Store new, wait, switch, delete old |
| Same file uploaded twice | Wasted work | Content fingerprint unchanged, so skip |
| Search index not ready yet | New chunks not findable for a few seconds | Wait until searchable before switching |
| Wrong file type | `.xlsx` uploaded | Rejected with the list of allowed types |
| One shop's rules leaking to another | Shop B's "15 days" in shop A's answer | Every search filtered by seller, in both databases |
| OTP question | "Someone asked for my OTP" | The rule is in the system prompt too, so it's answered even without searching |

---

## Issues we hit while building

| Issue | Fix | Lesson |
| --- | --- | --- |
| Anthropic has no embedding model | OpenAI's `text-embedding-3-small` through the same company gateway | Check what your gateway offers before choosing |
| Our test file split "Damaged, defective or wrong item" at the commas | Quote names that contain commas in YAML | Debug the test before the system |
| Keyword search missed "refund" vs "refunded" | Word stemming (Atlas: `lucene.english`) | Keyword search needs language settings |
| Hybrid scored below vector-only | Keyword votes count half | Equal weights aren't automatically right |
| The English setting never reached Atlas: a scripted edit silently did nothing | Rewrote the file; every edit now checks it applied | Verify that a change landed, not just that the script ran |
| `search_policies` was written but **never offered** to the model (same silent-edit cause). The agent said "I can't check our policy right now" on all 15 questions | Added it; a unit test now checks the full tool list | 0/15 is a loud signal: look for a wiring bug first |
| Re-upload left a few-second gap | Version switch after "searchable" | Search indexes lag behind writes |
| Atlas free tier: 3 search indexes max | Vectors moved to your Qdrant Cloud; evals share one index set under their own seller IDs | Know your plan's limits |
| Three correct answers failed the marking scheme ("paid online", "whether EMI is available", OTP without searching) | Widened or corrected those checks, with a note in each case | Exact-phrase grading is brittle: Phase 8 adds an AI grader |
| Long sections: overlap could push a piece over the size limit | Only carry the overlap paragraph if it fits | Unit tests on edge cases catch quiet bugs |

---

## Try it yourself

```bash
uv run uvicorn app.main:app --reload       # then open http://127.0.0.1:8000/
```

1. **Policies tab → Test retrieval:** click the presets and switch between **hybrid / vector / keyword**. Which mode finds "what does RTO mean"? Which finds "How long to Guwahati?"
2. **Chat tab:** try **Policy: sale return**, **Policy: COD fee** and **Not in policy**. Look for the citation in brackets.
3. **Upload:** make a small `gift.md` with a "## Gift wrapping" section and upload it. Ask the chat "do you offer gift wrapping?" again. Then delete it.
4. Run the tests:

```bash
uv run python -m evals.retrieval            # search test, in memory (free)
uv run python -m evals.retrieval --atlas    # search test on Qdrant + Atlas Search
uv run python -m evals.run --prefix policy- # 15 policy questions (about ₹36)
uv run python -m rag.ingest data/policies/desi-threads --wait   # re-load policies
```

---

## Quick quiz (answers hidden: click to open)

<details><summary>1. Why not just ask Claude "can I return a sale item?" without RAG?</summary>

It doesn't know *this* shop's rules. It would give a typical answer, confidently. RAG hands it the shop's actual rule.
</details>

<details><summary>2. Why chunk by heading instead of every 800 characters?</summary>

Each heading answers one kind of question, so a section is a complete, citable answer. Fixed-size pieces mixed several sections, so the agent couldn't say which rule it used.
</details>

<details><summary>3. "Guwahati" isn't in the policy. How did search still find the right section?</summary>

Vector search compares meaning. The embedding places Guwahati near "North-East states", which is in the Delivery time section.
</details>

<details><summary>4. If vector search is so good, why also use keyword search?</summary>

Embeddings blur exact numbers, codes and names ("₹49" vs "₹79", "RTO"). Keyword search matches those exactly. Hybrid got recall@3 of 1.00 vs 0.97 for vector alone.
</details>

<details><summary>5. The shop re-uploads returns.md. Why don't we delete the old chunks first?</summary>

Search indexes update a few seconds after a write. Deleting first left a gap where neither version was searchable. We store the new one, wait until it's searchable, switch, then delete.
</details>

<details><summary>6. All 15 policy questions failed on the first run. What was wrong?</summary>

The search tool was written but never added to the tool list, so the model didn't know it existed. A total failure usually means a wiring bug, not a quality problem.
</details>

<details><summary>7. When is RAG overkill?</summary>

When all the documents fit comfortably in the prompt. Desi Threads' policies are about 1,500 tokens, so pasting them would work for this one shop. RAG pays off with many or long documents.
</details>

---

## What's next

- **Stretch, contextual retrieval:** add a one-line summary of the whole document to each chunk before embedding, and measure the recall change. (Our "Document > Section" label is a light version of this already.)
- **Still open:** prompt caching (Phase 1 stretch). Each call now re-sends about 2,700 tokens of briefing and tool definitions.
- **Phase 4, MCP store connectors:** swap the fake store for real store APIs (Shopify-style) through MCP, so the same tools work for any shop.

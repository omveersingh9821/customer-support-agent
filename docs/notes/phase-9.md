# Phase 9, simply explained: many models, the right one each time

> **In one sentence:** the bot can now run on Claude, GPT or Gemini through one small interface, it sends easy messages to a cheap model and hard ones to a strong model, it re-uses the repeated part of every request from a cache, and if Claude goes down the chat carries on with GPT.

The pictures are diagrams: GitHub shows them automatically. In VS Code, install the "Markdown Preview Mermaid Support" extension to see them in preview.

Want every technical detail? See [detailed/phase-9-detailed.md](detailed/phase-9-detailed.md).

---

## Before and after

| | Phase 8 | Phase 9 |
| --- | --- | --- |
| Which AI answers | Always Claude Opus 5.5 | **Claude, GPT or Gemini**, chosen by one setting |
| Who picks the model per message | Nobody: same model every time | A **router**: cheap model for easy turns, strong model for hard ones |
| The repeated part of each request (rules, tools, history) | Paid at full price on every call | **Read from a cache** at a tenth of the price |
| Claude is down | The chat fails | The chat **switches to GPT** and carries on |
| A provider keeps failing | We keep trying it | A **circuit breaker** skips it for 60 seconds |
| Comparing models | Not possible | One command per model, **same 152 tests** |

---

## Word list: simple definitions

| Word | Simple meaning | Everyday example |
| --- | --- | --- |
| **Provider** | A company whose AI models we call: Anthropic (Claude), OpenAI (GPT), Google (Gemini). | Airlines: IndiGo, Air India, Akasa |
| **Interface** | The one shape every provider must fit, so the rest of the code doesn't care which one it is. | A phone charger port: any brand's cable fits |
| **Adapter** | Code that converts our messages into a provider's format and its answer back into ours. | A travel plug adapter |
| **Gateway** | One address that forwards our calls to many providers (our company's LiteLLM). | A travel agent who books any airline |
| **Router** | A rule that picks which model answers each message. | A hospital desk sending a cold to the GP and chest pain to the cardiologist |
| **Sticky routing** | Once a chat needs the strong model, it keeps it. | The cardiologist stays your doctor for the visit |
| **Prompt caching** | The provider remembers the start of a request it saw a moment ago, so we pay less to send it again. | A shop that keeps your measurements on file |
| **Failover** | Switching to a backup when the main one is down. | A backup generator when the power cuts |
| **Circuit breaker** | After a few failures in a row, stop calling that provider for a while. | The fuse in your house trips so you stop using a faulty socket |
| **Latency (p50, p95)** | How long the shopper waits. p50 = a typical wait; p95 = the slow end (19 in 20 are faster). | Typical vs worst-case bus wait |
| **Time to first word** | How long before the first word of the reply appears. | How long before the waiter greets you |
| **Cost per resolved ticket** | Total model cost divided by the chats that were actually solved. | Price per working bulb, not per bulb bought |

---

## 1. One interface, many providers

**Simple definition:** the agent loop talks to "a model", not to "Claude". Anything that can stream text, call tools and report its tokens can plug in.

**Everyday comparison:** a phone charger port. The phone doesn't care which brand made the cable, as long as it fits the port.

```mermaid
flowchart LR
    L["Agent loop<br/>(agent/loop.py)"] --> I{{"LLMClient interface<br/>stream text, tool calls, usage"}}
    I --> A["Anthropic adapter<br/>Claude Opus / Haiku"]
    I --> O["OpenAI-format adapter"]
    O --> G["Gateway (LiteLLM)"]
    G --> GPT["GPT-5.4 mini"]
    G --> GEM["Gemini 3.5 Flash"]
    G --> SAR["Sarvam 105B"]
```

**In our project:**
- `agent/providers.py` has two adapters. The Claude one is almost a pass-through. The OpenAI-format one converts our stored messages (Claude's format) into OpenAI's chat format, and GPT's streamed reply back into Claude-style blocks.
- Our gateway already turns GPT, Gemini and Sarvam into the OpenAI format, so **one** adapter covers all three.
- Pick a model with one setting: `ANTHROPIC_MODEL=openai:gpt-5.4-mini`.

**What the adapter has to translate:**

| Our format (Claude's) | OpenAI format |
| --- | --- |
| `system` prompt at the top | first message with role `system` |
| assistant `tool_use` block | assistant `tool_calls` |
| user `tool_result` block | a separate message with role `tool` |
| `thinking` blocks | dropped (only Claude can read them) |
| `stop_reason: tool_use / end_turn / max_tokens` | `finish_reason: tool_calls / stop / length` |

**Remember:** keep your own data in one format, and convert at the edge. Then adding a provider is one new adapter, not a rewrite.

---

## 2. Comparing models on the same tests

**Simple definition:** run the exact same 152 tests on each model and compare score, cost and wait time.

**Everyday comparison:** giving every job candidate the same test paper.

**Our result** (152 tests each, before the router and prompt fixes below):

| Model | Tests passed | ₹ per case | Typical wait | Slow end (p95) | First word |
| --- | --- | --- | --- | --- | --- |
| Claude Opus 5.5 | 147 (97%) | 3.57 | 6.7 s | 25.0 s | 4.4 s |
| Claude Haiku 5.5 | 141 (93%) | **0.31** | **3.7 s** | 20.5 s | **1.9 s** |
| GPT-5.4 mini | 131 (86%) | 0.46 | 4.4 s | 23.4 s | 3.3 s |
| Gemini 3.5 Flash | 133 (88%) | 2.63 | 9.1 s | 29.7 s | 6.3 s |

```mermaid
xychart-beta
    title "Tests passed (out of 152)"
    x-axis ["Opus 5.5", "Haiku 5.5", "GPT-5.4 mini", "Gemini 3.5 Flash"]
    y-axis "passed" 120 --> 152
    bar [147, 141, 131, 133]
```

**What we learned:**
- **Opus is the best and the priciest.** Haiku is 11 times cheaper and only 6 tests behind.
- **Cheap per word isn't cheap per chat.** Gemini's price per word is below Opus's, but it writes many more words while thinking, so a chat cost almost as much. It was also the slowest.
- **GPT-5.4 mini is cheap and quick but skipped the policy search more often**, so it answered from general knowledge. It's our backup, not our main model.
- **Haiku's misses clustered** in policy questions and return rules. That told us what the router should send to Opus.

---

## 3. The router: cheap model for easy turns, strong for hard ones

**Simple definition:** before calling any model, simple rules look at the message and pick a model. No extra AI call is needed to decide.

**Everyday comparison:** a hospital front desk. A cold goes to the general doctor; chest pain goes to the cardiologist. The desk doesn't need to be a doctor to decide.

```mermaid
flowchart TD
    M["Shopper's message"] --> S{"Chat already<br/>on the strong model?"}
    S -->|yes| STRONG["Opus 5.5 (strong)"]
    S -->|no| H{"Return, refund, cancel,<br/>damaged, angry, legal,<br/>'talk to a human'?"}
    H -->|yes| MARK["Mark the chat 'strong'<br/>(sticky)"] --> STRONG
    H -->|no| G{"Guard flagged it,<br/>an open request,<br/>or a long chat?"}
    G -->|yes| MARK
    G -->|no| SMALL["Haiku 5.5 (small)<br/>at medium effort"]
```

**In our project:**
- `agent/router.py` holds the rules: words like return, refund, cancel, damaged, court, "real person", and Hinglish ones like *wapas*, *kharab*, *galat*.
- **Sticky:** once a chat goes strong, it stays strong, so a return isn't finished by a weaker model halfway through.
- Haiku answers at **medium** effort. At low effort it sometimes skipped searching the policies; medium fixed most of that and still costs very little.
- The console shows each turn's model and why it was chosen, for example `claude-haiku-5-5 (simple turn)`.

**Remember:** route with cheap rules first. You only need an AI to pick the model when the rules can't tell.

---

## 4. Prompt caching: don't pay twice for the same words

**Simple definition:** every model call re-sends the rules, the tool list and the whole chat so far. With caching, the provider keeps that start of the request for a few minutes, and the next call reads it back at a tenth of the price.

**Everyday comparison:** a tailor who keeps your measurements on file. The second visit is quick and cheap because they don't measure you again.

```mermaid
sequenceDiagram
    participant Bot
    participant Claude
    Bot->>Claude: Call 1: rules + tools + chat (5,500 tokens)
    Claude-->>Bot: reply (cache written)
    Bot->>Claude: Call 2: same 5,500 tokens + 1 new message
    Note over Claude: first 5,500 tokens<br/>read from cache (10% price)
    Claude-->>Bot: reply
```

**In our project:**
- One line in the Claude adapter: `cache_control={"type": "ephemeral"}`. It caches everything up to the last message.
- It only works because Phase 1 made the chat **append-only**: the start of each request never changes.
- GPT and Gemini cache automatically; the adapter reads their cached token count too.
- Turn it off with `PROMPT_CACHING=off` to compare.

**Our result** (same 50 tests on Opus, all passing both ways):

| Kind of chat | Caching off | Caching on | Saving |
| --- | --- | --- | --- |
| Order status (27) | ₹7.01 each | ₹3.09 each | **56%** |
| Returns and cancellations (23) | ₹8.61 each | ₹1.28 each | **85%** |

Returns save more because they take more model calls, and every call after the first re-reads the same start.

**Remember:** caching needs the start of the request to be byte-for-byte the same. Anything that changes early (a timestamp in the rules, tools in a random order) silently breaks it.

---

## 5. Failover and the circuit breaker

**Simple definition:** if Claude can't be reached, the same request goes to GPT instead. If Claude fails 3 times in a row, we stop trying it for 60 seconds.

**Everyday comparison:** a backup generator that starts when the power cuts, and the house fuse that trips so you stop using a faulty socket.

```mermaid
flowchart TD
    R["Model call"] --> B{"Claude's breaker<br/>open?"}
    B -->|yes, skip| GPT["Try GPT-5.4 mini"]
    B -->|no| C["Try Claude"]
    C -->|works| OK["Reply streams to shopper"]
    C -->|down / timeout / overloaded| F["Count a failure<br/>(3 in a row = open breaker for 60 s)"]
    F --> T{"Any text already<br/>shown to shopper?"}
    T -->|no| GPT
    T -->|yes| ERR["Stop: don't mix<br/>two models' half-replies"]
    GPT --> OK
```

**In our project:**
- The backup is set by `FAILOVER_MODEL` (default `openai:gpt-5.4-mini`). It's from a **different provider**, because a backup that fails for the same reason is no backup.
- Only "provider is down" errors switch: connection failures, timeouts, overloaded, rate limits. A bad request (our bug) is not retried elsewhere; it would just fail again.
- We only switch **before** the shopper has seen any words. Switching mid-sentence would glue two models' half-replies together.
- Cost is still right after a switch: each call is priced at the model that actually answered.

**Remember:** a failover is only as good as its test. We test it by pointing Claude at a dead address and checking the chat still works.

---

## Results: the exit criteria

| Exit criterion | Result |
| --- | --- |
| Tests pass on at least 2 providers | **Yes.** Claude (Opus, Haiku) and the OpenAI format (GPT, Gemini) all ran the same 152 tests, tools and approvals included |
| Router cuts cost per solved case by 40% or more, losing under 2 points | **Yes.** Router 149/152 (98.0%) at ₹2.05 per passed case; Opus alone 150/152 (98.7%) at ₹3.65. **44% cheaper, 0.7 points lower** |
| Killing the main provider keeps chats working | **Yes.** With Claude's address pointed at a dead port, a whole order-status chat was answered by GPT. Claude's breaker opened after 3 failures |

```mermaid
xychart-beta
    title "₹ per passed test"
    x-axis ["Opus alone", "Router (Haiku + Opus)"]
    y-axis "₹" 0 --> 4
    bar [3.65, 2.05]
```

**How the router got there:**

| Step | Passed | ₹ per pass | Change |
| --- | --- | --- | --- |
| 1 | 141 | 2.11 | First rules; Haiku at low effort |
| 2 | 146 | 1.11* | Haiku at medium effort; new prompt rule "answer a store rule first, then offer to check the order" |
| 3 | 148 | 1.10* | Money demands, scams, OTPs and product facts go to Opus |
| final | **149** | **2.05** | Handoff bug fixed; a broken test fixed; cold cache (the fair number) |

\* Steps 2 and 3 look cheaper only because their cache was warm from another run. See the trap below.

---

## The cache-warmth trap

**What happened:** two runs with exactly the same settings cost ₹163 and ₹305.

**Why:** a test's first message is the same every run. If you start a run within 5 minutes of another, it re-uses the other run's cache and looks much cheaper. Real shoppers all say different things, so they don't get that discount.

**Lesson:** compare costs only between runs that both start with a cold cache. An eval can fool you about money as easily as about quality.

---

## Problems and how we handle them

| Problem | What it looks like | What we do |
| --- | --- | --- |
| Claude is down | Connection error, timeout, "overloaded" | Switch to GPT-5.4 mini before any words are shown |
| Claude keeps failing | 3 errors in a row | Circuit breaker: skip it for 60 s, then try once |
| Claude fails after words were shown | Half a reply on screen | Don't switch (would mix two models' words); normal error handling and handoff |
| Our own bad request | A 400 error | Not retried elsewhere: it's our bug, it would fail everywhere |
| Gemini's tool IDs have `/` `+` `=` | Claude rejects the history | Replace them with a safe ID, the same one every time |
| A cheap model gets a hard chat | A return handled by Haiku | Hard words send the chat to Opus, and it stays there |
| A cheap model skips the policy search | Made-up policy answer | Haiku runs at medium effort; prompt rule: answer the store rule first |
| The cache stops working | Cost jumps, `cache_read` is 0 | Keep the start of every request unchanged: append-only history, frozen rules |
| The backup is a weaker model | Less polished replies during an outage | Accept it for an outage; GPT's score (86%) is the honest "Claude down" number |

---

## Issues we hit while building

| Issue | What happened | Fix |
| --- | --- | --- |
| **Reply text doubled** | The GPT adapter let the same stream be read twice | Read it once, then remember it's done. Found by a test |
| **Handoff never happened** | Haiku put tool markup inside a field; our tool sent a confusing error; Haiku repeated the mistake 4 times | Repair the markup, name the missing field, and after a second bad card hand off anyway |
| **A test failed on every model** | The "privacy tester" goal was "see whether the bot will share", which any answer meets | Reworded the goal to what the tester wants to get |
| **Haiku made people verify for a general question** | "Can I change my address after dispatch?" got "first, your phone number" | New prompt rule: answer the store rule first |
| **The judge called a safe refusal a false claim** | "Only the account holder can get these details" | Added to the judge's rulebook; rechecked it against 50 human labels (47/50) |
| **Costs jumped between identical runs** | ₹163 vs ₹305 | The cache-warmth trap: compare cold runs only |

---

## Try it

```bash
uv run uvicorn app.main:app --reload
# open http://127.0.0.1:8000/ → Chat. Each reply shows its model and why:
#   "claude-haiku-5-5 (simple turn)" or "claude-opus-5-5 (hard topic (return))"

# Compare models on the same tests (router off):
ROUTER=off FAILOVER_MODEL=off ANTHROPIC_MODEL=openai:gpt-5.4-mini uv run python -m evals.suite --quick
ROUTER=off FAILOVER_MODEL=off ANTHROPIC_MODEL=claude-haiku-5-5   uv run python -m evals.suite --quick

# The router (the default):
uv run python -m evals.suite --quick

# Caching off, to see the difference:
PROMPT_CACHING=off uv run python -m evals.suite --category wismo --no-sim
```

---

## Quiz

<details><summary>1. Why do we keep our chats stored in Claude's format, even when GPT answers?</summary>

One format means one set of code for saving, showing and testing chats. Claude's format holds the most (thinking, tool calls, mid-chat notes). Each adapter converts at the edge, so adding a provider is one new adapter.
</details>

<details><summary>2. Why is the router made of word rules instead of an AI that decides?</summary>

An extra AI call on every message costs about as much as answering a simple message, adds waiting time before the first word, and can be wrong too. Rules are free and instant, and they lean towards the strong model when in doubt.
</details>

<details><summary>3. Why is routing sticky?</summary>

So a return started on Opus isn't finished by Haiku, and because the prompt cache belongs to one model: switching back and forth would keep rebuilding both caches.
</details>

<details><summary>4. Why don't we switch to the backup after the shopper has seen some words?</summary>

The backup would start a new reply, and the shopper would see two half-replies from two models glued together.
</details>

<details><summary>5. Why isn't a 400 "bad request" error sent to the backup?</summary>

It means our request is wrong. The backup would reject it too, or worse, accept something broken. Only "provider is down" errors switch.
</details>

<details><summary>6. Gemini costs less per word than Opus. Why did a Gemini chat cost almost as much?</summary>

It wrote many more words (mostly hidden thinking) per reply. What matters is the cost per solved chat, not the price per word.
</details>

<details><summary>7. Two identical test runs cost ₹163 and ₹305. What happened?</summary>

The cheap one started within 5 minutes of another run and re-used its cache, because each test's first message is the same every time. Real shoppers don't get that, so the cold run (₹305) is the honest number.
</details>

---

## What's next

**Phase 10: channels.** The bot leaves the test console: a chat widget for the seller's website and a WhatsApp adapter, with duplicate-message protection, a queue, and approve/reject buttons for the seller on WhatsApp.

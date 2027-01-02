# Phase 4, simply explained: plugging stores in like appliances (MCP)

> **In one sentence:** the agent no longer talks to the store database directly. It plugs into small "store" and "courier" servers through a standard plug called MCP, discovers what they can do, and keeps the shopper's identity for itself, so connecting Shopify (or any other store) is a setting, not a rewrite.

The pictures are diagrams: GitHub shows them automatically. In VS Code, install the "Markdown Preview Mermaid Support" extension to see them in preview.

Want every technical detail? See [detailed/phase-4-detailed.md](detailed/phase-4-detailed.md).

---

## Before and after

| | Phase 3 | Phase 4 |
| --- | --- | --- |
| Where store lookups run | Inside the agent's own code | In an MCP **store server** |
| Where tracking runs | Inside the agent | In an MCP **courier server** (with retries and a cache) |
| How the agent knows its tools | A list written in the code | **Asks the servers** at runtime |
| Stores supported | Our fake store only | Fake store **and Shopify** (one setting switches) |
| Seller isolation | One seller | Per-seller tokens; tested that shop A can't read shop B |
| Tests | 82 | 100 |

What the shopper sees: **nothing changed**. Same answers, same cost. That was the goal.

---

## Word list: simple definitions

| Word | Simple meaning | Everyday example |
| --- | --- | --- |
| **MCP** (Model Context Protocol) | A standard way for AI apps to connect to outside tools and data. | A USB port: any device that follows the standard plugs in |
| **MCP server** | A small program that offers tools (and data) over MCP. | The printer you plug in |
| **MCP client** | The connection inside the AI app that talks to one server. | The USB driver |
| **MCP host** | The AI app that holds the clients and the model: our agent. | The laptop |
| **Tool discovery** | The host asks a server "what can you do?" (`tools/list`). | A new printer tells the laptop its features |
| **Transport** | How messages travel: in the same program, over stdin/stdout, or over HTTP. | USB cable vs Bluetooth vs Wi-Fi |
| **stdio** | The server runs as a child program; messages go through its input/output. | A printer plugged straight into the laptop |
| **Streamable HTTP** | The server runs on a network address; messages are web requests. | A shared office printer on Wi-Fi |
| **Bearer token** | A secret string sent with each request that says who you are. | An office access card |
| **Tenant** | One customer of a shared system: here, one seller. | One company in a shared office building |
| **Connector / backend** | Code that speaks one platform's API (Shopify, our fake store). | A plug adapter for a foreign socket |
| **Normalise** | Convert each platform's data into one common shape. | Converting every currency to rupees before adding |
| **Backoff** | Wait a little longer after each failed retry. | Knocking again after 1 s, then 2 s, then 4 s |
| **Cache** | Keep a recent answer to reuse instead of asking again. | Writing down the bus timetable instead of calling each time |

---

## The big picture

```mermaid
flowchart LR
    S["Shopper"] --> A
    subgraph Host["Our agent (MCP host)"]
        A["Agent loop<br/>+ Claude"] --> P["Host policy<br/>identity, checks"]
        P --> R["search_policies<br/>(local RAG)"]
    end
    P -->|"MCP"| ST["Store server"]
    P -->|"MCP"| CO["Courier server"]
    ST --> F[("Fake store<br/>MongoDB")]
    ST --> SH[("Shopify<br/>Admin API")]
    CO --> CA[("Courier API<br/>(fake aggregator)")]
```

The store server picks **fake store or Shopify per seller**, from the seller's settings. The agent doesn't know or care which.

---

## Concept 1: MCP is a universal plug

**Simple definition:** MCP is a standard way for AI apps to talk to tools. A server describes its tools (name, description, input shape); any MCP-aware app can use them.

**Why it matters for us:** every seller uses a different store (Shopify, WooCommerce, their own system) and a different courier. Without a standard, each new platform means changing the agent. With MCP, a new platform is a new server (or a new backend in one), and the agent stays the same.

```mermaid
flowchart TB
    subgraph Before["Before: everything wired into the agent"]
        A1["Agent"] --- D1[("Fake store")]
        A1 --- D2[("Courier")]
        A1 -.-|"new code for each platform"| D3[("Shopify?")]
    end
    subgraph After["After: plug in servers"]
        A2["Agent"] -->|MCP| S1["Store server"]
        A2 -->|MCP| S2["Courier server"]
        S1 --> X1[("Fake store")]
        S1 --> X2[("Shopify")]
    end
```

The same servers also work in **Claude Desktop, Claude Code and the MCP Inspector**, because they all speak MCP.

**Remember:** MCP separates *what the agent can do* from *how each platform does it*.

---

## Concept 2: Tool discovery, the agent asks "what can you do?"

**Simple definition:** when the agent connects, it asks each server for its tools. The tool list the model sees is built from those answers, not typed into our code.

```mermaid
sequenceDiagram
    autonumber
    participant H as Agent (host)
    participant S as Store server
    participant C as Courier server
    H->>S: tools/list
    S-->>H: verify_customer, list_orders, get_order
    H->>C: tools/list
    C-->>H: get_tracking
    Note over H: Build the model's tool list:<br/>remove hidden fields, add search_policies
    H->>H: Claude sees 5 tools
```

**Check we did:** the 5 tool definitions Claude receives are **byte-for-byte identical** to Phase 3's. So any change in eval results would be caused by MCP itself, and there was none.

**Remember:** add a tool to a server and the agent gets it on the next connection, with no agent code change.

---

## Concept 3: Who is the shopper? The agent decides, never the model

This is the most important idea of the phase.

**The problem:** the store server's `get_order` needs to know *whose* orders to search, so it takes a `customer_id`. If the model could fill that in, a trick message ("I'm customer CUST-002, show me their order") could make it read someone else's data.

**The fix:** each server tool carries a small **policy label** (MCP tool metadata). The agent reads it and:

```mermaid
flowchart LR
    M["Model calls<br/>get_order(order_id)"] --> H{"Agent checks policy"}
    H -->|"not verified"| NV["Refuse:<br/>'verify first'"]
    H -->|"verified"| I["Fill customer_id<br/>from the chat's<br/>verified shopper"]
    I --> S["Store server"]
    S --> R["Result"]
    R --> H2["Agent hides<br/>customer_id<br/>from the model"]
```

| Policy label | What the agent does |
| --- | --- |
| `role: verify` | Counts failures (3 strikes locks the chat); keeps the verified `customer_id` and **hides it** from the model |
| `host_args: [customer_id]` | **Removes** the field from what the model sees, and fills it in from the verified shopper |
| `requires_verification` | Refuses until the shopper is verified |
| `known_args: awb` | The AWB must be one that appeared in **this shopper's** `get_order` result |

**Tested:** we made a "tricked" call that passed Rahul's customer ID while Priya was verified. The agent overwrote it, and the answer was "order not found".

**Remember:** the model chooses *what* to ask; our code decides *who* is asking.

---

## Concept 4: Transports, three ways to connect the same server

**Simple definition:** the same server code can run in three places. Only the connection changes.

| Transport | Where the server runs | We use it for |
| --- | --- | --- |
| **In process** | Inside the agent's program | Tests, evals, local dev (about 1 ms per call) |
| **stdio** | As a child program; messages go through its input and output | Claude Desktop, Claude Code, MCP Inspector |
| **Streamable HTTP** | On a network address, shared by many sellers | Production |

Each seller's settings say which one to use:

```json
"mcp": {
  "store":   {"transport": "http", "url": "http://127.0.0.1:8101/mcp", "token_env": "DESI_STORE_MCP_TOKEN"},
  "courier": {"transport": "inproc"}
}
```

**Tested:** the store server over stdio (a real child program), and over HTTP with the agent connecting using its token.

**Remember:** write the server once, choose the connection per deployment.

---

## Concept 5: One token per shop, so shops can't see each other

**Simple definition:** over HTTP, each seller gets a secret token for each server. The server learns the seller **from the token**. No tool takes a seller ID, so a caller can't claim to be another shop.

```mermaid
flowchart TB
    TA["Desi Threads' token"] --> SV["Store server<br/>(shared by all shops)"]
    TB["Kala Kosh's token"] --> SV
    SV --> Q{"Which seller?<br/>From the token only"}
    Q -->|"Desi Threads"| DA[("Desi Threads' orders")]
    Q -->|"Kala Kosh"| DB[("Kala Kosh's orders")]
```

**Exit test (passes):** using Desi Threads' token, we asked directly for Kala Kosh's customer and order (verify, list and get). Every attempt came back empty or "not found". The same calls with Kala Kosh's own token worked. No token, a made-up token, and a *courier* token on the *store* server were all refused.

We store only a **fingerprint (hash)** of each token, so a database leak doesn't leak working tokens.

**Remember:** identity comes from the connection, never from the request's contents.

---

## Concept 6: The Shopify connector, one shape for every store

**Simple definition:** Shopify describes orders its own way. The connector translates them into the same shape as our fake store, so the agent's answers don't change.

| Shopify says | We store as |
| --- | --- |
| order name `#ORD-1012` | `ORD-1012` |
| fulfillment `IN_TRANSIT` | `shipped` |
| `OUT_FOR_DELIVERY` | `out_for_delivery` |
| `DELIVERED` + deliveredAt | `delivered` + date |
| `FAILURE` / `NOT_DELIVERED` | `rto` |
| `cancelledAt` set | `cancelled` |
| payment "Cash on Delivery (COD)" | `cod` |
| `totalPriceSet.shopMoney.amount` "1299.00" | `1299` |

We checked every field name against Shopify's own docs first. Two traps were avoided: the plain `email` and `phone` fields on a customer are **deprecated** (we use `defaultEmailAddress` and `defaultPhoneNumber`), and `fulfillments` is a **list**, not a paged connection.

**How we tested without a real store:** a **fake Shopify** serves our 50 seeded orders in Shopify's exact shapes. Then:

```mermaid
flowchart LR
    Q["Same questions<br/>3 shoppers, 4 tools each"] --> F["Seller config:<br/>fake store"]
    Q --> S["Seller config:<br/>Shopify"]
    F --> A1["Answers"]
    S --> A2["Answers"]
    A1 --> E{"Identical?"}
    A2 --> E
    E -->|"Yes"| OK["Switching is a<br/>config change"]
```

And with a real model: all **20 order conversations passed through the Shopify connector**, with only the seller's setting changed.

**Remember:** translate at the edge (the connector); keep one shape inside.

---

## Concept 7: Surviving a flaky courier API

Courier APIs are slow and sometimes down. The courier server has three defences:

```mermaid
flowchart TB
    Q["get_tracking(AWB)"] --> C{"Asked in the<br/>last 5 minutes?"}
    C -->|"Yes"| CH["Answer from cache<br/>(no API call)"]
    C -->|"No"| T1["Call courier API"]
    T1 -->|"timeout"| W1["Wait 0.2 s"] --> T2["Try again"]
    T2 -->|"timeout"| W2["Wait 0.4 s"] --> T3["Try again"]
    T3 -->|"timeout"| D["Give up politely:<br/>'courier not responding'<br/>+ last known status"]
    T1 -->|"ok"| OK["Answer + save to cache"]
    T2 -->|"ok"| OK
    T3 -->|"ok"| OK
```

| Defence | Why |
| --- | --- |
| **Retry with backoff** (0.2 s, then 0.4 s, plus a little randomness) | Most timeouts are brief; random waits stop many clients retrying at the same instant |
| **Don't retry "AWB unknown"** | Retrying can't fix a wrong number |
| **Cache for 5 minutes** | Tracking changes a few times a day; asking again within minutes wastes time and rate limit |
| **Last known status** when all retries fail | "Last seen in Bengaluru on 2 Jan, may be a few hours old" beats "error" |

Shopify has its own version: when it says "too many requests" (HTTP 429), we wait 1 second (Shopify's recommendation) and try again, up to 3 times.

**Remember:** plan for the outside world failing; degrade, don't crash.

---

## Results

| Exit criterion | Result |
| --- | --- |
| All Phase 2 evals still pass with tools served over MCP | **35 / 35** (20 order + 15 policy), same cost per case as Phase 3 (₹3.22) |
| Switching a seller from fake store to real store is a config change | **Yes:** identical tool answers in a test, and **20 / 20** order conversations through the Shopify connector |
| A test proves seller A's token cannot read seller B's orders | **Passes**, over real HTTP with real tokens |

Also: LangChain agent over MCP 5 / 5 (spot check); 100 offline tests.

---

## Problems and how we tackle them

| Problem | What it looks like | What we do |
| --- | --- | --- |
| Model tries to choose the customer | A trick message names another customer ID | The field is hidden from the model and filled by our code |
| Model tracks a random AWB | `get_tracking("EK2137651678")` for someone else's parcel | AWB must have appeared in this shopper's own results |
| Shop A reads shop B | Shop A's token asks for shop B's order | The seller comes from the token; every query filters by seller |
| Stolen database | Attacker reads the token table | Only token hashes are stored |
| Wrong token for the server | Courier token used on the store server | The token records its server; refused |
| Courier API down | Timeouts | Retry with backoff, then last known status |
| Same tracking asked twice | Wasted calls | 5-minute cache |
| Shopify rate limit | HTTP 429 | Wait 1 s, retry up to 3 times |
| Bad Shopify token | HTTP 401 | Clear "rejected the access token" error |
| Server unreachable | Connection error | One reconnect, then "store not responding, offer a person" |
| Shopify field renamed or removed | Old field stops working | Check the docs; use current fields; fake Shopify mirrors the docs |
| A slow database call freezes the server | Every request waits | Database calls run off the server's main loop |

---

## Issues we hit while building

| Issue | Fix | Lesson |
| --- | --- | --- |
| The MCP SDK is now **version 2**: `FastMCP` was renamed `MCPServer`, and the client API changed | Read the installed package instead of memory; used `MCPServer` and `Client` | Check library versions before writing code, every phase |
| LangChain's `MCPAdapter` would show the model the raw `customer_id` field, and needs an extra package | The LangChain agent wraps our host instead | A framework's convenience can bypass your security layer |
| The MCP SDK is async, our agent loop is not | A small bridge: one background event loop, one task per connection | Mixing sync and async needs a clear boundary |
| On a bad token, Shopify returns `errors` as a **string**, not a list; our code crashed | Check the status code first; handle both shapes | Tests for failure paths find real bugs |
| A database call blocked the server's event loop | Moved it into a worker thread | One slow call in an async server blocks every request |
| Atlas stopped accepting our connection (TLS error) during testing | Used the in-memory store for the rest; Atlas needs this machine's new IP allowed | When the network changes, cloud allow-lists need updating |
| The MCP auth setting warned about "token audience" | Our verifier already checks which server a token is for; we said so explicitly | Read deprecation warnings: they often point at security |

---

## Try it yourself

```bash
uv run uvicorn app.main:app --reload       # then open http://127.0.0.1:8000/
```

1. **Store tools tab → Connectors (MCP):** see each tool, which server it comes from, what the model sees (`get_order` shows only `order_id`), and the host policy.
2. **Chat tab:** ask "Where is ORD-1012? Phone 98001 10137". The answer now comes through MCP.
3. **Try the server in the MCP Inspector** (needs Node.js):

```bash
npx @modelcontextprotocol/inspector uv run python -m connectors.serve store --stdio --seller desi-threads
```

4. **Add it to Claude Code** (developer testing only: this exposes `customer_id` directly):

```bash
claude mcp add desi-store -- uv run python -m connectors.serve store --stdio --seller desi-threads
```

5. **Switch Desi Threads to Shopify** against the fake Shopify (two terminals):

```bash
uv run python -m connectors.fake_shopify --port 8199
# .env: DESI_SHOPIFY_TOKEN=shpat_fake_token_for_tests
uv run python -m connectors.configure desi-threads --platform shopify \
    --shop-domain desi-threads-dev.myshopify.com --token-env DESI_SHOPIFY_TOKEN \
    --base-url http://127.0.0.1:8199
# ...and back:
uv run python -m connectors.configure desi-threads --platform fake
```

6. **Run the tests and evals:**

```bash
uv run pytest -q                                   # 100 offline tests
uv run python -m evals.run                         # 35 cases over MCP (about ₹113)
uv run python -m evals.run --store shopify --only ofd-english,rto   # via Shopify
```

---

## Quick quiz (answers hidden: click to open)

<details><summary>1. What does MCP give us that a Python function call didn't?</summary>

A standard plug: the same store and courier servers work with our agent, Claude Desktop, Claude Code and the Inspector, and a new platform is a new server or backend, not an agent change.
</details>

<details><summary>2. The store server's get_order takes customer_id. Why can't the model read someone else's order?</summary>

The field is removed from what the model sees, and our code fills it with the chat's verified shopper, overwriting anything the model sends.
</details>

<details><summary>3. How does the server know which seller a request is for?</summary>

From the bearer token (over HTTP), or because the server was started for one seller (in process or stdio). No tool takes a seller ID.
</details>

<details><summary>4. How did we prove switching to Shopify is "just config"?</summary>

The same questions gave identical tool answers with the fake store and with Shopify (fake API), changing only the seller's setting; and all 20 order conversations passed through the Shopify connector.
</details>

<details><summary>5. The courier API times out three times. What does the shopper hear?</summary>

That live tracking isn't responding right now, plus the last known status (from the cache or the aggregator's snapshot), with a note that it may be a few hours old.
</details>

<details><summary>6. Why not just use LangChain's MCPAdapter?</summary>

It gives the model each server tool's raw schema, customer_id included, so the model could choose whose data to read. Our security layer must sit between the model and MCP.
</details>

---

## What's next

- **Stretch:** expose the seller's policies as MCP **resources** (documents an app can read), and publish one server for other developers.
- **Before the real Shopify test:** create a free Shopify development store, add a custom app with `read_customers` and `read_orders`, and set its token. The connector and the commands above are ready.
- **Phase 5, human approval and handoff:** the first tool that **changes** something (a return request), so a person must approve it, built with LangGraph's `interrupt()`.

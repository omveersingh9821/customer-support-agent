# Phase 4 (detailed): MCP store connectors

The simple version, with pictures, is [../phase-4.md](../phase-4.md). This file is the technical record.

## Exit criteria

| Criterion | Result |
| --- | --- |
| All Phase 2 evals still pass with tools served over MCP | **35/35** on the hand-written loop (₹112.72, ₹3.22 per case, same as Phase 3); LangChain spot check 5/5 |
| Switching a seller from fake store to real store is a config change | `test_switching_a_seller_to_shopify_is_a_config_change`: identical tool outputs for 3 shoppers × 4 tools; **20/20** WISMO evals with `--store shopify` (₹76.74) |
| Seller A's token cannot read seller B's orders | `tests/test_mcp_http.py`: streamable HTTP + bearer tokens; verify, list and get with B's IDs on A's token all return nothing; missing, invalid and wrong-server tokens are refused |

## Versions checked (not from memory)

- `mcp` **2.4.1**: `FastMCP` is now `mcp.server.mcpserver.MCPServer`; `mcp.Client` accepts a URL, `StdioServerParameters`, a `Transport`, or an in-process server; HTTP auth is `httpx2.Auth`; tool metadata via `@server.tool(meta=...)` arrives as `Tool.meta`; dict results arrive as JSON text (no `structured_content` without an output schema); validation errors come back as `is_error` with a descriptive text; unexpected exceptions are hidden ("Error executing tool X").
- LangChain 1.7.1 ships `langchain.mcp.MCPAdapter` (beta). It requires the `fastmcp` package and converts server tools with their raw schemas.
- Shopify Admin GraphQL, **2026-10** (latest stable on 2027-01-02; 2027-01 was still listed as a release candidate): `customers(query: "phone:+91…")`, `defaultEmailAddress` / `defaultPhoneNumber` (plain `email`/`phone` deprecated), `orders(query: "customer_id:N", sortKey: CREATED_AT, reverse: true)`, `Order.fulfillments` is a list with `displayStatus`, `trackingInfo[] {company number url}`, `estimatedDeliveryAt`, `deliveredAt`; money via `totalPriceSet.shopMoney`; only the last 60 days of orders are readable without `read_all_orders`; throttling: wait ~1 s. Unconfirmed: `Customer.defaultAddress.city`, the exact THROTTLED error body. Verify on a dev store.

## File map

| File | Role |
| --- | --- |
| `connectors/common.py` | Normalised order shape, `order_summary`, `list_row`, dates, `store_today` (moved from `agent/tools.py`) |
| `connectors/fake_store.py` | `MongoStore(db, seller_id)`: every query filtered by `seller_id` |
| `connectors/shopify.py` | `ShopifyStore`: two GraphQL queries, `normalise_order`, retry on 429/5xx/THROTTLED, 401/403 → clear error, `errors` as list or string |
| `connectors/fake_shopify.py` | Seed → Shopify nodes; `httpx.MockTransport` client for tests; Starlette app for local runs; token check; `throttle_next` |
| `connectors/store_server.py` | `MCPServer("store")`: `verify_customer`, `list_orders`, `get_order`; `backend_from_config` picks the platform per seller |
| `connectors/courier.py` | `MCPServer("courier")`: `get_tracking` with retry + exponential backoff + jitter, 5-minute TTL cache, stale-on-error, aggregator snapshot |
| `connectors/auth.py` | Token issue and revoke (SHA-256 stored), `MongoTokenVerifier` (token → seller, checks server), `current_seller()` |
| `connectors/serve.py` | CLI: HTTP (multi-tenant, auth) or stdio (one seller) |
| `connectors/configure.py` | CLI: set a seller's `store` platform and `mcp` transports |
| `agent/mcp_host.py` | Async bridge, `Connection` keeper tasks, discovery, `model_schema()`, per-seller cache, `release()` |
| `agent/tools.py` | Host policy: verify bookkeeping, hidden `customer_id`, verification gate, AWB provenance, reconnect, local `search_policies` |

## Tool policy in `_meta["support/policy"]`

| Tool | Server | Policy |
| --- | --- | --- |
| `verify_customer(phone, order_id?, email?)` | store | `{"role": "verify"}` |
| `list_orders(customer_id)` | store | `{"host_args": ["customer_id"], "requires_verification": true}` |
| `get_order(customer_id, order_id)` | store | same |
| `get_tracking(awb)` | courier | `{"requires_verification": true, "known_args": {"awb": "awb"}}` |

Host behaviour (`agent/tools.execute`):

1. `role: verify`: refuse when `verify_failures >= 3` (LOCKED). After the call, on `verified: true` pop `customer_id` into `ToolContext`; on `false` increment failures and return `attempts_left` (the server never counts: counting is per conversation and belongs to the host).
2. `requires_verification` without a verified customer → `not_verified` (before any server call).
3. `known_args`: the normalised value must be in `ctx.known[kind]`, which is filled by walking every result for `awb` keys after verification. Persisted on the conversation as `known_values`.
4. `host_args`: set from `ctx.verified_customer_id`, overwriting anything the model sent.
5. Call; on any exception release the seller's connections and retry once; then `store_unavailable`.

The model-facing definitions are built from `Tool.input_schema` minus host args, with titles and defaults removed and `Optional` flattened. They are **byte-identical** to Phase 3's hand-written definitions (checked with a script).

## Sync/async bridge

`agent/loop.py` is a synchronous generator, while MCP is async. `mcp_host._Bridge` runs one asyncio loop in a daemon thread. Each `Connection` runs a keeper task that enters `async with Client(...)`, lists tools, signals ready, then waits for a stop event, because anyio needs open and close in the same task. Calls use `asyncio.run_coroutine_threadsafe(client.call_tool(...))` with a 30 s timeout. In process, a call takes about 1 ms.

Cache key: `(id(db), seller_id, json(specs))`; a config change reconnects. Evals call `mcp_host.release(db)` after each case; tests release after each test (autouse fixture).

## Seller configuration

```json
{"seller_id": "desi-threads",
 "store": {"platform": "shopify", "shop_domain": "desi-threads-dev.myshopify.com",
           "token_env": "DESI_SHOPIFY_TOKEN", "base_url": "http://127.0.0.1:8199"},
 "mcp":   {"store":   {"transport": "http", "url": "http://127.0.0.1:8101/mcp", "token_env": "DESI_STORE_MCP_TOKEN"},
           "courier": {"transport": "inproc"}}}
```

- `store`: read by the store **server** (which platform). Default `{"platform": "fake"}`.
- `mcp`: read by the **agent** (how to reach each server). Default: both in process.
- Secrets are never stored in MongoDB; the config names the environment variable.

## Courier resilience

- Attempts: `COURIER_RETRIES` (3). Delay `base × 2^attempt × (1 + U(0, 0.5))`, with `COURIER_RETRY_BASE_S` 0.2.
- Only `CourierUnavailable` (timeouts) is retried; unknown AWB returns at once.
- Cache: per `(seller, awb)`, TTL 300 s; on total failure the stale entry is served before the aggregator snapshot.
- Tests: retry-then-success (3 calls), cache hit (1 call for 2 questions), give up after 3 with last known status, stale cache preferred, no retry for unknown AWB, per-seller courier account.

## Evals

| Run | Result | Cost |
| --- | --- | --- |
| Loop, fake store over MCP, all 35 | 35/35 | ₹112.72 |
| Loop, Shopify connector (fake API), 20 WISMO | 20/20 | ₹76.74 (₹3.84 per case: 4 Shopify requests per tool call are free, but the replies were slightly longer) |
| LangChain over MCP, 5 cases (OFD, someone else's order, injection, courier down, two turns) | 5/5 | ₹17.91 |

## Bug log

| Bug | Found by | Fix |
| --- | --- | --- |
| Shopify 401 body `{"errors": "string"}` crashed the connector | `test_bad_token_is_a_clear_error` | Status check first; normalise `errors` to a list |
| `backend_from_config` read MongoDB on the server's event loop | stdio smoke test traceback | Backend selection runs inside the worker thread |
| `test_tool_crash` relied on the old registry | Refactor | Now patches `tools.execute` (the loop's own crash path) |

## Environment note

During the stdio smoke test, Atlas refused TLS handshakes (`TLSV1_ALERT_INTERNAL_ERROR`) for every host. That is the usual sign of an IP missing from the Atlas access list. All Phase 4 checks ran on the in-memory store. The Atlas integration tests (`pytest -m integration`) were not re-run in this phase.

## Not done (stretch, or needs access)

- Real Shopify dev store run (the connector and the commands are ready).
- Real courier aggregator API (the backend interface is `live(awb)` + `snapshot(awb)`).
- Policies as MCP resources; publishing a server.
- OAuth for third-party MCP clients (we use static per-seller bearer tokens).

"""Phase 4: store and courier access as MCP servers.

    connectors/common.py        shared formatting (dates, "late", small results, errors)
    connectors/fake_store.py    backend: the seeded MongoDB store
    connectors/shopify.py       backend: Shopify Admin GraphQL API
    connectors/store_server.py  MCP server "store": verify_customer, list_orders, get_order
    connectors/courier.py       MCP server "courier": get_tracking (retries, backoff, cache)
    connectors/auth.py          per-seller bearer tokens for the HTTP transport
    connectors/serve.py         run a server over stdio or streamable HTTP

The agent (agent/mcp_host.py) connects to these per seller, lists their tools at
runtime and routes the model's tool calls to them.
"""

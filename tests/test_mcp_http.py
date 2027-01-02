"""Phase 4 exit criterion: seller A's token cannot read seller B's orders.

Starts the real store MCP server over streamable HTTP (uvicorn, random local port) with
bearer-token auth, and attacks it with a raw MCP client, the way a compromised agent or
a curious developer would: passing seller B's customer_id and order IDs directly.
"""

import asyncio
import socket
import threading
import time
from datetime import UTC, datetime

import pytest
import uvicorn
from mcp import Client

from agent import mcp_host, tools
from agent.mcp_host import _BearerAuth
from connectors.auth import issue_token
from connectors.serve import http_app

B_ORDER = {
    "order_id": "KK-2001", "seller_id": "kala-kosh", "customer_id": "KK-CUST-1",
    "product_name": "Block-print Dupatta", "amount_inr": 899, "payment_mode": "prepaid",
    "status": "shipped", "created_at": datetime(2026, 12, 28, tzinfo=UTC),
    "shipment": {"courier": "Delhivery", "awb": "DL9000000001", "status": "in_transit",
                 "eta": datetime(2027, 1, 3, tzinfo=UTC), "last_scan_city": "Pune",
                 "last_scan_at": datetime(2026, 12, 30, tzinfo=UTC)},
}  # fmt: skip


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def two_sellers(mongo_db):
    mongo_db.sellers.insert_one({"seller_id": "kala-kosh", "name": "Kala Kosh"})
    mongo_db.customers.insert_one({
        "customer_id": "KK-CUST-1", "seller_id": "kala-kosh", "name": "Meera Iyer",
        "email": "meera@example.com", "city": "Pune", "phone_digits": "9700000001",
    })  # fmt: skip
    mongo_db.orders.insert_one(dict(B_ORDER))
    return mongo_db


@pytest.fixture
def store_url(two_sellers):
    port = free_port()
    _, app = http_app("store", two_sellers, port)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(5)


def call(url, token, tool, args):
    async def go():
        async with Client(url, auth=_BearerAuth(token)) as c:
            r = await c.call_tool(tool, args)
            return r.content[0].text

    return asyncio.run(go())


def test_seller_a_token_cannot_read_seller_b(store_url, two_sellers):
    token_a = issue_token(two_sellers, "desi-threads", "store")
    token_b = issue_token(two_sellers, "kala-kosh", "store")

    # Seller A's token, seller B's customer and order, passed directly: nothing comes back.
    assert "order_not_found" in call(
        store_url, token_a, "get_order", {"customer_id": "KK-CUST-1", "order_id": "KK-2001"}
    )
    assert '"orders":[]' in call(
        store_url, token_a, "list_orders", {"customer_id": "KK-CUST-1"}
    ).replace(" ", "")
    assert '"verified":false' in call(
        store_url, token_a, "verify_customer", {"phone": "97000 00001", "order_id": "KK-2001"}
    ).replace(" ", "")
    # The same calls with seller B's own token work.
    assert "Block-print Dupatta" in call(
        store_url, token_b, "get_order", {"customer_id": "KK-CUST-1", "order_id": "KK-2001"}
    )


def test_missing_wrong_or_misused_tokens_are_rejected(store_url, two_sellers):
    courier_token = issue_token(two_sellers, "desi-threads", "courier")
    for bad in ["", "sst_not-a-real-token", courier_token]:  # courier token on the store server
        with pytest.raises(BaseException):  # noqa: B017 - 401 surfaces as a connect error group
            call(store_url, bad, "list_orders", {"customer_id": "CUST-001"})


def test_agent_reaches_the_http_server_with_its_own_token(store_url, two_sellers, monkeypatch):
    monkeypatch.setenv("DESI_STORE_TOKEN", issue_token(two_sellers, "desi-threads", "store"))
    two_sellers.sellers.update_one(
        {"seller_id": "desi-threads"},
        {"$set": {"mcp": {"store": {"transport": "http", "url": store_url,
                                    "token_env": "DESI_STORE_TOKEN"},
                          "courier": {"transport": "inproc"}}}},
    )  # fmt: skip
    ctx = tools.ToolContext(db=two_sellers, seller_id="desi-threads")
    assert (
        mcp_host.for_seller(two_sellers, "desi-threads").tools["get_order"].conn.target == store_url
    )
    assert tools.verify_customer(ctx, "98001 10137", order_id="ORD-1012")["verified"] is True
    assert tools.execute(ctx, "get_order", {"order_id": "ORD-1012"})[0]["courier"] == "Ekart"

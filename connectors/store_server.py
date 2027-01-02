"""MCP server "store": customer verification and order lookups, for any store platform.

Tools (what the model sees is decided by the agent host, see agent/mcp_host.py):

    verify_customer(phone, order_id?, email?)  -> match or no match (+ customer_id)
    list_orders(customer_id)                   -> recent orders, newest first
    get_order(customer_id, order_id)           -> one order, small and pre-formatted

IDENTITY STAYS WITH THE HOST. Lookups take a customer_id, but each of those tools
carries `_meta["support/policy"] = {"host_args": ["customer_id"], ...}`. The agent host
removes customer_id from the schema the model sees and fills it from the conversation's
verified customer. The model can't choose whose orders to read.

SELLER COMES FROM THE CONNECTION. Over HTTP the bearer token says which seller
(connectors/auth.py); in process or over stdio the server is built for one seller.
No tool takes a seller_id.

Which platform (fake MongoDB store or Shopify) is chosen per seller by
`backend_from_config`: switching a seller is a config change.
"""

import os
from collections.abc import Callable
from typing import Annotated, Protocol

import anyio
from mcp.server.mcpserver import MCPServer
from pydantic import Field
from pymongo.database import Database

from connectors.auth import current_seller
from connectors.common import (
    drop_empty,
    error,
    fmt_date,
    list_row,
    normalise_order_id,
    order_summary,
)

POLICY = "support/policy"
HOST_IDENTITY = {POLICY: {"host_args": ["customer_id"], "requires_verification": True}}
# Phase 5. INTERNAL tools are never shown to the model: only our workflows call them.
# WRITE tools change the store; the host lets only an approved workflow action call them.
INTERNAL = {POLICY: {"visibility": "internal", "host_args": ["customer_id"]}}
WRITE = {POLICY: {"visibility": "internal", "write": True, "host_args": ["customer_id"]}}


class StoreBackend(Protocol):
    platform: str

    def find_customer(self, phone: str) -> dict | None: ...
    def customer_orders(self, customer_id: str, limit: int = 10) -> list[dict]: ...
    def count_orders(self, customer_id: str) -> int: ...
    def get_order(self, customer_id: str, order_id: str) -> dict | None: ...
    def existing_return(self, order_id: str) -> dict | None: ...
    def list_returns(self, customer_id: str) -> list[dict]: ...
    def create_return(
        self, customer_id: str, order_id: str, reason: str, resolution: str, key: str
    ) -> dict: ...
    def cancel_order(self, customer_id: str, order_id: str, key: str) -> dict: ...


def backend_from_config(db: Database, seller_id: str) -> StoreBackend:
    """The seller's `store` config picks the platform:
        {"platform": "fake"}                                             (default)
        {"platform": "shopify", "shop_domain": "x.myshopify.com", "token_env": "SHOPIFY_..."}
    Secrets stay in the environment; the config only names the variable."""
    seller = db.sellers.find_one({"seller_id": seller_id}, {"store": 1}) or {}
    cfg = seller.get("store") or {"platform": "fake"}  # None (not connected yet) = fake
    if cfg["platform"] == "shopify":
        from connectors.shopify import ShopifyStore

        if cfg.get("token_enc"):  # Phase 11: a token the seller entered, stored encrypted
            from store import secrets

            token = secrets.decrypt(cfg["token_enc"])
        else:
            token = os.environ.get(cfg.get("token_env", "SHOPIFY_ADMIN_TOKEN"), "")
        return ShopifyStore(cfg["shop_domain"], token, base_url=cfg.get("base_url"))
    from connectors.fake_store import MongoStore

    return MongoStore(db, seller_id)


Phone = Annotated[
    str,
    Field(
        min_length=6,
        max_length=20,
        description="Phone number the shopper gave, any format "
        "(e.g. 98765 43210 or +91-98765-43210).",
    ),
]
OrderId = Annotated[
    str,
    Field(
        min_length=3, max_length=20, description="Order ID: ORD- followed by digits, like ORD-0000."
    ),
]
CustomerId = Annotated[str, Field(min_length=1, max_length=80)]


def build_store_server(
    backend_for: Callable[[str], StoreBackend],
    default_seller: str | None = None,
    **server_kwargs,
) -> MCPServer:
    """server_kwargs go to MCPServer, e.g. auth= and token_verifier= for HTTP."""
    mcp = MCPServer(
        "store",
        instructions="Read-only store lookups for customer support. Lookups need a "
        "customer_id from a successful verify_customer.",
        **server_kwargs,
    )

    async def run(method: str, *args):
        seller = current_seller(default_seller)  # from the connection, never from the model

        def work():  # backend choice reads the seller's config: keep it off the event loop too
            return getattr(backend_for(seller), method)(*args)

        return await anyio.to_thread.run_sync(work)

    @mcp.tool(
        description="Verify the shopper's identity. Call this as soon as the shopper has "
        "given their phone number AND an order ID (or email), before any other tool. Until "
        "it returns verified: true you must not share any order information.",
        meta={POLICY: {"role": "verify"}},
    )
    async def verify_customer(
        phone: Phone,
        order_id: Annotated[
            str | None,
            Field(max_length=20, description="Order ID: ORD- followed by digits, like ORD-0000."),
        ] = None,
        email: Annotated[
            str | None,
            Field(max_length=120, description="Email the shopper gave, if they have no order ID."),
        ] = None,
    ) -> dict:
        if not order_id and not email:
            return error(
                "missing_proof",
                "Verification needs the phone plus an order ID or email.",
                "Ask the shopper for one of their order IDs (or their email).",
            )
        customer = await run("find_customer", phone)
        ok = False
        if customer and order_id:
            ok = await run("get_order", customer["customer_id"], normalise_order_id(order_id))
            ok = ok is not None
        if customer and email and not ok:
            ok = (customer.get("email") or "").lower() == email.strip().lower()
        if not ok:
            # Never say WHICH part was wrong: that would help someone guess.
            return {"verified": False}
        return drop_empty(
            {
                "verified": True,
                "customer_id": customer[
                    "customer_id"
                ],  # the host keeps this; the model never sees it
                "first_name": (customer.get("name") or "").split(" ")[0] or None,
                "city": customer.get("city"),
                "orders_on_file": await run("count_orders", customer["customer_id"]),
            }
        )

    @mcp.tool(
        description="List the verified shopper's recent orders (newest first) with status. "
        "Call it when the shopper asks about 'my order' without saying which one, or asks "
        "about all orders.",
        meta=HOST_IDENTITY,
    )
    async def list_orders(customer_id: CustomerId) -> dict:
        rows = [list_row(o) for o in await run("customer_orders", customer_id, 10)]
        active = [
            r["order_id"] for r in rows if r["status"] in ("placed", "shipped", "out_for_delivery")
        ]
        return {"orders": rows, "active_order_ids": active}

    @mcp.tool(
        description="Get one order's details: product, amount, payment, status, courier, AWB, "
        "ETA and whether it is late. Call it when the shopper asks about a specific order.",
        meta=HOST_IDENTITY,
    )
    async def get_order(customer_id: CustomerId, order_id: OrderId) -> dict:
        order = await run("get_order", customer_id, normalise_order_id(order_id))
        if order is None:
            # Same answer whether it doesn't exist or belongs to someone else: no data leak.
            return error(
                "order_not_found",
                f"No order {order_id} for this shopper.",
                "Ask the shopper to check the order ID, or call list_orders.",
            )
        return drop_empty(order_summary(order))

    # ---------------------------------------------------------------- Phase 5 (internal)

    @mcp.tool(
        description="Raw facts about one order, for return and cancellation rules.", meta=INTERNAL
    )
    async def get_order_facts(customer_id: CustomerId, order_id: OrderId) -> dict:
        order = await run("get_order", customer_id, normalise_order_id(order_id))
        if order is None:
            return error(
                "order_not_found",
                f"No order {order_id} for this shopper.",
                "Ask the shopper to check the order ID.",
            )
        delivered = order.get("delivered_at")
        return {
            "order_id": order["order_id"],
            "status": order["status"],
            "product": order["product_name"],
            "category": order.get("category"),  # None when the platform doesn't say
            "on_sale": order.get("on_sale"),
            "amount_inr": order["amount_inr"],
            "payment_mode": order["payment_mode"],
            "delivered_on": delivered.date().isoformat() if delivered else None,
            "existing_return": await run("existing_return", order["order_id"]),
        }

    @mcp.tool(description="The shopper's return requests and their status.", meta=INTERNAL)
    async def list_returns(customer_id: CustomerId) -> dict:
        rows = await run("list_returns", customer_id)
        return {
            "returns": [
                drop_empty(
                    {
                        "return_id": r["return_id"],
                        "order_id": r["order_id"],
                        "status": r["status"],
                        "reason": r.get("reason"),
                        "pickup_date": fmt_date(r.get("pickup_date")),
                    }
                )
                for r in rows
            ]
        }

    @mcp.tool(description="WRITE: create a return and book the reverse pickup.", meta=WRITE)
    async def create_return(
        customer_id: CustomerId,
        order_id: OrderId,
        reason: Annotated[str, Field(max_length=300)],
        resolution: Annotated[str, Field(pattern="^(refund|exchange)$")],
        idempotency_key: Annotated[str, Field(min_length=6, max_length=80)],
    ) -> dict:
        r = await run(
            "create_return",
            customer_id,
            normalise_order_id(order_id),
            reason,
            resolution,
            idempotency_key,
        )
        return drop_empty(
            {
                "return_id": r["return_id"],
                "order_id": r["order_id"],
                "status": r["status"],
                "pickup_date": fmt_date(r.get("pickup_date")),
                "pickup_courier": r.get("pickup_courier"),
                "already_done": r.get("already_done"),
            }
        )

    @mcp.tool(description="WRITE: cancel an order that has not shipped.", meta=WRITE)
    async def cancel_order(
        customer_id: CustomerId,
        order_id: OrderId,
        idempotency_key: Annotated[str, Field(min_length=6, max_length=80)],
    ) -> dict:
        return await run("cancel_order", customer_id, normalise_order_id(order_id), idempotency_key)

    return mcp

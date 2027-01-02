"""Phase 4: the Shopify connector, against a fake Shopify Admin API.

The fake serves the SAME shoppers and orders as our seed, in Shopify's shapes. So the
strongest test is parity: switch a seller's config from fake store to Shopify, and the
agent's tools must give identical answers.
"""

import pytest

from agent import tools
from connectors import shopify
from connectors.fake_shopify import FAKE_TOKEN, FakeShopify

SHOPIFY_CONFIG = {
    "platform": "shopify",
    "shop_domain": "desi-threads-dev.myshopify.com",
    "token_env": "DESI_SHOPIFY_TOKEN",
}


@pytest.fixture
def fake_shopify(monkeypatch):
    fake = FakeShopify()
    monkeypatch.setattr(shopify, "http_client", fake.client)
    monkeypatch.setattr(shopify, "THROTTLE_WAIT_S", 0)
    monkeypatch.setenv("DESI_SHOPIFY_TOKEN", FAKE_TOKEN)
    return fake


def answers(db, seller_config=None):
    """Verify three shoppers and read their orders through the agent's tools."""
    if seller_config:
        db.sellers.update_one({"seller_id": "desi-threads"}, {"$set": {"store": seller_config}})
    out = []
    for phone, order_id in [
        ("98001 10137", "ORD-1012"),
        ("98002 10274", "ORD-1004"),
        ("98014 11918", "ORD-1013"),
    ]:
        ctx = tools.ToolContext(db=db, seller_id="desi-threads")
        out.append(tools.verify_customer(ctx, phone, order_id=order_id))
        out.append(tools.execute(ctx, "list_orders", {})[0])
        out.append(tools.execute(ctx, "get_order", {"order_id": order_id})[0])
        out.append(tools.execute(ctx, "get_tracking", {"awb": out[-1].get("awb", "none")})[0])
    return out


def test_switching_a_seller_to_shopify_is_a_config_change(mongo_db, fake_shopify):
    before = answers(mongo_db)  # fake store (default config)
    from agent import mcp_host

    mcp_host.release()
    after = answers(mongo_db, SHOPIFY_CONFIG)  # Shopify: only the seller's config changed
    assert fake_shopify.requests > 0  # really went through the Shopify connector
    assert after == before


def test_shopify_orders_normalise_to_our_statuses(fake_shopify):
    store = shopify.ShopifyStore("x.myshopify.com", FAKE_TOKEN)
    customer = store.find_customer("+91 98001 10137")
    assert customer["name"] == "Priya Sharma" and customer["city"] == "Jaipur"
    orders = {o["order_id"]: o for o in store.customer_orders(customer["customer_id"])}
    assert orders["ORD-1012"]["status"] == "out_for_delivery"
    assert orders["ORD-1012"]["shipment"]["awb"] == "EK1405126228"
    assert {o["payment_mode"] for o in orders.values()} <= {"cod", "prepaid"}


def test_another_shoppers_order_is_not_found_on_shopify(fake_shopify):
    store = shopify.ShopifyStore("x.myshopify.com", FAKE_TOKEN)
    priya = store.find_customer("98001 10137")["customer_id"]
    assert store.get_order(priya, "ORD-1004") is None  # Rahul's order


def test_throttling_is_retried(fake_shopify):
    fake_shopify.throttle_next = 2  # two 429s, then success
    store = shopify.ShopifyStore("x.myshopify.com", FAKE_TOKEN)
    assert store.find_customer("98001 10137")["name"] == "Priya Sharma"
    fake_shopify.throttle_next = 5  # more than MAX_ATTEMPTS
    with pytest.raises(shopify.ShopifyError):
        store.find_customer("98001 10137")


def test_bad_token_is_a_clear_error(fake_shopify):
    with pytest.raises(shopify.ShopifyError, match="rejected the access token"):
        shopify.ShopifyStore("x.myshopify.com", "wrong").find_customer("98001 10137")

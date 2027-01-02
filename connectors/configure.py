"""Switch a seller's store platform or MCP transport: a CONFIG change, no code change.

    # which platform the store server talks to for this seller
    uv run python -m connectors.configure desi-threads --platform fake
    uv run python -m connectors.configure desi-threads --platform shopify \\
        --shop-domain desi-threads-dev.myshopify.com --token-env DESI_SHOPIFY_TOKEN
    #   (local test against connectors/fake_shopify.py: add --base-url http://127.0.0.1:8199)

    # how the agent reaches the servers (default: in process)
    uv run python -m connectors.configure desi-threads --transport http \\
        --store-url http://127.0.0.1:8101/mcp --store-token-env DESI_STORE_MCP_TOKEN \\
        --courier-url http://127.0.0.1:8102/mcp --courier-token-env DESI_COURIER_MCP_TOKEN
    uv run python -m connectors.configure desi-threads --transport inproc

    uv run python -m connectors.configure desi-threads --show
"""

import argparse
import json

from dotenv import load_dotenv


def main() -> None:
    load_dotenv(".env")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("seller_id")
    p.add_argument("--show", action="store_true")
    p.add_argument("--platform", choices=["fake", "shopify"])
    p.add_argument("--shop-domain")
    p.add_argument("--token-env", default="SHOPIFY_ADMIN_TOKEN")
    p.add_argument("--base-url", help="override the Shopify URL (fake Shopify for local tests)")
    p.add_argument("--transport", choices=["inproc", "http"])
    for role in ("store", "courier"):
        p.add_argument(f"--{role}-url")
        p.add_argument(f"--{role}-token-env")
    a = p.parse_args()

    from store.db import get_db

    db = get_db()
    update = {}
    if a.platform == "fake":
        update["store"] = {"platform": "fake"}
    elif a.platform == "shopify":
        if not a.shop_domain:
            p.error("--platform shopify needs --shop-domain")
        update["store"] = {
            "platform": "shopify",
            "shop_domain": a.shop_domain,
            "token_env": a.token_env,
        } | ({"base_url": a.base_url} if a.base_url else {})
    if a.transport == "inproc":
        update["mcp"] = {"store": {"transport": "inproc"}, "courier": {"transport": "inproc"}}
    elif a.transport == "http":
        update["mcp"] = {
            role: {
                "transport": "http",
                "url": getattr(a, f"{role}_url"),
                "token_env": getattr(a, f"{role}_token_env"),
            }
            for role in ("store", "courier")
        }
        if not all(v["url"] and v["token_env"] for v in update["mcp"].values()):
            p.error("--transport http needs --store-url/--store-token-env and the courier ones")
    if update:
        db.sellers.update_one({"seller_id": a.seller_id}, {"$set": update})
    seller = db.sellers.find_one({"seller_id": a.seller_id}, {"_id": 0, "store": 1, "mcp": 1})
    print(json.dumps(seller or {"error": "no such seller"}, indent=2))


if __name__ == "__main__":
    main()

"""A fake Shopify Admin GraphQL API, for testing the Shopify connector without a store.

It serves OUR seeded shoppers and orders in Shopify's shapes (as documented on
shopify.dev, version 2026-10), so the same questions can run through either backend and
must give the same answers:

    our order                      Shopify
    ORD-1012                       name "#ORD-1012" (a store with order prefix "ORD-")
    status shipped                 fulfillment displayStatus IN_TRANSIT
    status out_for_delivery        OUT_FOR_DELIVERY
    status delivered               DELIVERED + deliveredAt
    status rto                     FAILURE
    status cancelled               cancelledAt set, no fulfillment
    payment cod                    paymentGatewayNames ["Cash on Delivery (COD)"]

It only understands the two queries connectors/shopify.py sends, checks the access
token, and can simulate throttling (HTTP 429) to test the retry.

    uv run python -m connectors.fake_shopify --port 8199      # run it as a local server
"""

import argparse
import json
import re

import httpx

from store.seed import build_documents

FAKE_TOKEN = "shpat_fake_token_for_tests"

DISPLAY = {
    "shipped": "IN_TRANSIT",
    "out_for_delivery": "OUT_FOR_DELIVERY",
    "delivered": "DELIVERED",
    "rto": "FAILURE",
}


def _iso(dt):
    return dt.isoformat().replace("+00:00", "Z") if dt else None


def _customer_gid(customer_id: str) -> str:
    return f"gid://shopify/Customer/{7000 + int(re.sub(r'\D', '', customer_id))}"


def shopify_data(seller_id: str = "desi-threads") -> dict:
    """Our seed, converted to Shopify nodes."""
    docs = build_documents()
    customers = [
        {
            "id": _customer_gid(c["customer_id"]),
            "firstName": c["name"].split(" ")[0],
            "lastName": " ".join(c["name"].split(" ")[1:]) or None,
            "displayName": c["name"],
            "defaultEmailAddress": {"emailAddress": c["email"]},
            "defaultPhoneNumber": {"phoneNumber": f"+91{c['phone_digits']}"},
            "defaultAddress": {"city": c["city"]},
        }
        for c in docs["customers"]
        if c["seller_id"] == seller_id
    ]
    orders = []
    for o in docs["orders"]:
        if o["seller_id"] != seller_id:
            continue
        ship = o.get("shipment")
        fulfillments = []
        if ship and o["status"] in DISPLAY:
            fulfillments.append(
                {
                    "displayStatus": DISPLAY[o["status"]],
                    "createdAt": _iso(o["created_at"]),
                    "inTransitAt": _iso(o["created_at"]),
                    "deliveredAt": _iso(o.get("delivered_at")),
                    "estimatedDeliveryAt": _iso(ship.get("eta")),
                    "trackingInfo": [
                        {
                            "company": ship["courier"],
                            "number": ship["awb"],
                            "url": f"https://track.example/{ship['awb']}",
                        }
                    ],
                }
            )
        orders.append(
            {
                "id": f"gid://shopify/Order/{5000 + int(re.sub(r'\D', '', o['order_id']))}",
                "name": f"#{o['order_id']}",
                "createdAt": _iso(o["created_at"]),
                "cancelledAt": _iso(o["created_at"]) if o["status"] == "cancelled" else None,
                "displayFulfillmentStatus": "FULFILLED" if fulfillments else "UNFULFILLED",
                "paymentGatewayNames": ["Cash on Delivery (COD)"]
                if o["payment_mode"] == "cod"
                else ["Razorpay"],
                "totalPriceSet": {
                    "shopMoney": {"amount": f"{o['amount_inr']:.2f}", "currencyCode": "INR"}
                },
                "customer": {"id": _customer_gid(o["customer_id"])},
                "lineItems": {"nodes": [{"title": o["product_name"], "quantity": 1}]},
                "fulfillments": fulfillments,
            }
        )
    return {"customers": customers, "orders": orders}


class FakeShopify:
    def __init__(self, data: dict | None = None, token: str = FAKE_TOKEN):
        self.data = data or shopify_data()
        self.token = token
        self.throttle_next = 0  # how many requests to answer with HTTP 429
        self.requests = 0

    def answer(self, query: str, variables: dict) -> dict:
        q = variables.get("q", "")
        if "customers(" in query:
            phone = q.removeprefix("phone:")
            nodes = [
                c for c in self.data["customers"] if c["defaultPhoneNumber"]["phoneNumber"] == phone
            ]
            return {"data": {"customers": {"nodes": nodes[:2]}}}
        if "orders(" in query:
            cid = q.removeprefix("customer_id:")
            nodes = [o for o in self.data["orders"] if o["customer"]["id"].endswith(f"/{cid}")]
            nodes.sort(key=lambda o: o["createdAt"], reverse=True)
            return {"data": {"orders": {"nodes": nodes[: variables.get("n", 10)]}}}
        return {"errors": [{"message": "Unknown query in fake Shopify"}]}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        if request.headers.get("X-Shopify-Access-Token") != self.token:
            return httpx.Response(401, json={"errors": "[API] Invalid API key or access token"})
        if self.throttle_next > 0:
            self.throttle_next -= 1
            return httpx.Response(429, json={"errors": [{"message": "Throttled"}]})
        body = json.loads(request.content)
        return httpx.Response(200, json=self.answer(body["query"], body.get("variables") or {}))

    def client(self) -> httpx.Client:
        """An httpx client whose requests go to this fake instead of the network."""
        return httpx.Client(transport=httpx.MockTransport(self.handle))


def main() -> None:
    import uvicorn
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    fake = FakeShopify()

    async def graphql(request: Request):
        req = httpx.Request(
            "POST", str(request.url), headers=request.headers.raw, content=await request.body()
        )
        resp = fake.handle(req)
        return JSONResponse(resp.json(), status_code=resp.status_code)

    p = argparse.ArgumentParser(description="Run the fake Shopify Admin API")
    p.add_argument("--port", type=int, default=8199)
    a = p.parse_args()
    app = Starlette(routes=[Route("/admin/api/{version}/graphql.json", graphql, methods=["POST"])])
    print(f"Fake Shopify on http://127.0.0.1:{a.port}  token: {FAKE_TOKEN}")
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()

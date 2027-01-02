"""Store backend: Shopify Admin GraphQL API (read-only).

Maps Shopify's data onto our normalised order shape (connectors/common.py), so the agent
gives the same answers whatever platform the seller uses. Field names were checked
against shopify.dev (API version 2026-10):

- Customer email/phone live in defaultEmailAddress / defaultPhoneNumber (the plain
  `email` and `phone` fields are deprecated).
- Order.fulfillments is a LIST (not a connection); each has displayStatus,
  trackingInfo[] {company, number, url}, estimatedDeliveryAt, deliveredAt.
- Money is totalPriceSet.shopMoney.amount (the plain totalPrice is deprecated).
- By default only the last 60 days of orders are readable (read_all_orders for more).

Scopes needed: read_customers, read_orders. Rate limits: a leaky bucket per app and
store; when throttled we wait 1 s and retry (Shopify's recommended backoff).
"""

import os
import time
from datetime import datetime

import httpx

from store.db import phone_digits

API_VERSION = os.getenv("SHOPIFY_API_VERSION", "2026-10")
MAX_ATTEMPTS = 3
THROTTLE_WAIT_S = 1.0  # Shopify's recommended backoff for a throttled request


def http_client() -> httpx.Client:
    """Replaced in tests with connectors.fake_shopify.FakeShopify().client."""
    return httpx.Client(timeout=15)


CUSTOMER_QUERY = """
query FindCustomer($q: String!) {
  customers(first: 2, query: $q) {
    nodes {
      id firstName lastName displayName
      defaultEmailAddress { emailAddress }
      defaultPhoneNumber { phoneNumber }
      defaultAddress { city }
    }
  }
}"""

ORDERS_QUERY = """
query CustomerOrders($q: String!, $n: Int!) {
  orders(first: $n, query: $q, sortKey: CREATED_AT, reverse: true) {
    nodes {
      id name createdAt cancelledAt
      displayFulfillmentStatus
      paymentGatewayNames
      totalPriceSet { shopMoney { amount currencyCode } }
      customer { id }
      lineItems(first: 5) { nodes { title quantity } }
      fulfillments(first: 5) {
        displayStatus createdAt inTransitAt deliveredAt estimatedDeliveryAt
        trackingInfo(first: 1) { company number url }
      }
    }
  }
}"""

# Shopify fulfillment displayStatus -> our order status
SHIPPED = {
    "CONFIRMED", "LABEL_PRINTED", "LABEL_PURCHASED", "CARRIER_PICKED_UP", "PICKED_UP",
    "IN_TRANSIT", "DELAYED", "ATTEMPTED_DELIVERY", "FULFILLED", "MARKED_AS_FULFILLED",
    "SUBMITTED", "READY_FOR_PICKUP",
}  # fmt: skip


class ShopifyError(Exception):
    pass


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _numeric_id(gid: str) -> str:
    return gid.rsplit("/", 1)[-1]  # gid://shopify/Customer/123 -> 123


def normalise_order(node: dict) -> dict:
    """One Shopify order node -> our normalised order."""
    fulfillments = [
        f for f in node.get("fulfillments") or [] if f.get("displayStatus") != "CANCELED"
    ]
    latest = max(fulfillments, key=lambda f: f["createdAt"], default=None)
    display = (latest or {}).get("displayStatus")
    if node.get("cancelledAt"):
        status = "cancelled"
    elif display == "DELIVERED":
        status = "delivered"
    elif display == "OUT_FOR_DELIVERY":
        status = "out_for_delivery"
    elif display in ("FAILURE", "NOT_DELIVERED"):
        status = "rto"
    elif display in SHIPPED:
        status = "shipped"
    else:
        status = "placed"
    items = [li["title"] for li in node["lineItems"]["nodes"]]
    product = (
        items[0] + (f" and {len(items) - 1} more" if len(items) > 1 else "") if items else "Order"
    )
    gateways = " ".join(node.get("paymentGatewayNames") or []).lower()
    tracking = ((latest or {}).get("trackingInfo") or [{}])[0] if latest else {}
    shipment = (
        {
            "courier": tracking.get("company"),
            "awb": (tracking.get("number") or "").upper() or None,
            "eta": _ts(latest.get("estimatedDeliveryAt")),
        }
        if latest
        else None
    )
    return {
        "order_id": node["name"].lstrip("#"),
        "customer_id": _numeric_id((node.get("customer") or {}).get("id", "")),
        "product_name": product,
        "amount_inr": round(float(node["totalPriceSet"]["shopMoney"]["amount"])),
        "payment_mode": "cod"
        if ("cash on delivery" in gateways or "cod" in gateways.split())
        else "prepaid",
        "status": status,
        "created_at": _ts(node["createdAt"]),
        "delivered_at": _ts((latest or {}).get("deliveredAt")) if status == "delivered" else None,
        "shipment": shipment,
    }


class ShopifyStore:
    platform = "shopify"

    def __init__(
        self,
        shop_domain: str,
        token: str,
        base_url: str | None = None,
        client: httpx.Client | None = None,
    ):
        if not token:
            raise ShopifyError("No Shopify Admin API token configured for this seller.")
        root = base_url or f"https://{shop_domain}"
        self.url = f"{root}/admin/api/{API_VERSION}/graphql.json"
        self.http = client or http_client()
        self.headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}

    def _query(self, query: str, variables: dict) -> dict:
        for attempt in range(MAX_ATTEMPTS):
            r = self.http.post(
                self.url, json={"query": query, "variables": variables}, headers=self.headers
            )
            if r.status_code in (401, 403):
                raise ShopifyError("Shopify rejected the access token (check scopes).")
            body = (
                r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            )
            # `errors` is a LIST of {message, extensions} for GraphQL errors, but a plain
            # STRING for some HTTP-level errors (found by test_bad_token_is_a_clear_error).
            errors = body.get("errors") or []
            errors = errors if isinstance(errors, list) else [{"message": str(errors)}]
            throttled = r.status_code == 429 or any(
                (e.get("extensions") or {}).get("code") == "THROTTLED" for e in errors
            )
            if throttled or r.status_code >= 500:
                if attempt + 1 < MAX_ATTEMPTS:
                    time.sleep(THROTTLE_WAIT_S)
                    continue
                raise ShopifyError(f"Shopify unavailable (HTTP {r.status_code})")
            if errors:
                raise ShopifyError(f"Shopify query error: {errors[0].get('message')}")
            return body["data"]
        raise ShopifyError("unreachable")

    # ---- StoreBackend ----

    def find_customer(self, phone: str) -> dict | None:
        # Shopify stores phones in E.164; our shoppers are Indian (+91).
        nodes = self._query(CUSTOMER_QUERY, {"q": f"phone:+91{phone_digits(phone)}"})["customers"][
            "nodes"
        ]
        if len(nodes) != 1:  # none, or ambiguous: never guess whose account it is
            return None
        c = nodes[0]
        return {
            "customer_id": _numeric_id(c["id"]),
            "name": " ".join(x for x in (c.get("firstName"), c.get("lastName")) if x)
            or c.get("displayName"),
            "email": (c.get("defaultEmailAddress") or {}).get("emailAddress"),
            "city": (c.get("defaultAddress") or {}).get("city"),
        }

    def customer_orders(self, customer_id: str, limit: int = 10) -> list[dict]:
        data = self._query(ORDERS_QUERY, {"q": f"customer_id:{customer_id}", "n": limit})
        # Belt and braces: drop anything the search returned for a different customer.
        return [
            o
            for o in map(normalise_order, data["orders"]["nodes"])
            if o["customer_id"] == customer_id
        ]

    def count_orders(self, customer_id: str) -> int:
        return len(self.customer_orders(customer_id, 50))

    def get_order(self, customer_id: str, order_id: str) -> dict | None:
        # Look inside THIS customer's orders only: another shopper's order is "not found".
        return next(
            (o for o in self.customer_orders(customer_id, 50) if o["order_id"] == order_id), None
        )

    # ---- Phase 5: facts and writes ----

    def existing_return(self, order_id: str) -> dict | None:
        return None  # TODO: read Order.returns once we request read_returns

    def list_returns(self, customer_id: str) -> list[dict]:
        return []

    def create_return(self, *args, **kwargs) -> dict:
        # Shopify has returnRequest/returnCreate mutations (write_returns scope). Until we
        # build and test them on a dev store, writes fail safely and go to a human.
        raise NotImplementedError("Returns are not automated for Shopify stores yet.")

    def cancel_order(self, *args, **kwargs) -> dict:
        raise NotImplementedError("Cancellation is not automated for Shopify stores yet.")

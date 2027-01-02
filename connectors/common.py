"""Formatting shared by every store backend, so Shopify and the fake store give the model
identical, small, pre-computed results (Phase 2 rule 2).

A backend returns orders in one NORMALISED shape (the fake store's shape):
    {order_id, product_name, amount_inr, payment_mode: "cod"|"prepaid",
     status: placed|shipped|out_for_delivery|delivered|rto|cancelled,
     created_at, delivered_at, shipment: {courier, awb, eta, ...} | None}
"""

import os
from datetime import date, datetime


def store_today() -> date:
    """The store's 'today' (the seed's fixed date unless STORE_TODAY is set), so dates and
    'late' are stable in tests and evals. A real deployment sets STORE_TODAY=live."""
    raw = os.getenv("STORE_TODAY")
    if raw == "live":
        return date.today()
    if raw:
        return date.fromisoformat(raw)
    from store.seed import TODAY

    return TODAY


def fmt_date(value: datetime | None) -> str | None:
    return None if value is None else f"{value.day} {value:%b %Y}"  # "2 Jan 2027"


def relative(value: datetime | None) -> str | None:
    if value is None:
        return None
    days = (value.date() - store_today()).days
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    if days > 1:
        return f"in {days} days"
    return f"{-days} day{'s' if days < -1 else ''} ago"


STATUS_MEANING = {
    "placed": "Order confirmed, not shipped yet.",
    "shipped": "Handed to the courier and on the way.",
    "out_for_delivery": "With the delivery person today.",
    "delivered": "Delivered.",
    "rto": "Delivery could not be completed; the parcel is going back to the seller (RTO).",
    "cancelled": "Order cancelled.",
}


def error(code: str, message: str, next_step: str) -> dict:
    return {"error": code, "message": message, "next_step": next_step}


def drop_empty(d: dict) -> dict:
    """Leave out null fields: fewer tokens, and nothing for the model to misread."""
    return {k: v for k, v in d.items() if v is not None}


def normalise_order_id(order_id: str) -> str:
    return order_id.strip().upper().lstrip("#")


def order_summary(order: dict) -> dict:
    ship = order.get("shipment") or {}
    eta = ship.get("eta")
    late = bool(eta and order["status"] == "shipped" and eta.date() < store_today())
    return {
        "order_id": order["order_id"],
        "product": order["product_name"],
        "amount_inr": order["amount_inr"],
        "payment": "Cash on delivery" if order["payment_mode"] == "cod" else "Prepaid",
        "status": order["status"],
        "status_meaning": STATUS_MEANING[order["status"]],
        "placed_on": fmt_date(order["created_at"]),
        "delivered_on": fmt_date(order.get("delivered_at")),
        "courier": ship.get("courier"),
        "awb": ship.get("awb"),
        "eta": fmt_date(eta),
        "eta_relative": relative(eta),
        "is_late": late,
    }


def list_row(order: dict) -> dict:
    s = order_summary(order)
    row = drop_empty(
        {k: s[k] for k in ("order_id", "product", "status", "placed_on", "eta", "delivered_on")}
    )
    # Phase 2 bug fix: without this flag a late order was listed as "expected by 30 Dec".
    return row | ({"is_late": True} if s["is_late"] else {})

"""A fake courier tracking API (stands in for Delhivery, Ekart, Blue Dart, Shadowfax).

Real courier APIs are slow, sometimes down, and return long scan histories. This
fake keeps those properties so the agent has to cope with them:

- Scans are built from the order's shipment, so they always agree with the store.
- An outage can be switched on per courier with COURIER_OUTAGE=Shadowfax,Ekart
  (or "all"). Then `track()` raises CourierUnavailable, like a timeout would.
"""

import os
from datetime import timedelta

from pymongo.database import Database


class CourierUnavailable(Exception):
    pass


def outage_couriers() -> set[str]:
    raw = os.getenv("COURIER_OUTAGE", "")
    return {c.strip().lower() for c in raw.split(",") if c.strip()}


def _order_for(db: Database, awb: str, seller_id: str | None) -> dict | None:
    query = {"shipment.awb": awb.strip().upper()}
    if seller_id:
        query["seller_id"] = seller_id  # an aggregator account belongs to one seller
    return db.orders.find_one(query, {"_id": 0})


def last_known(db: Database, awb: str, seller_id: str | None = None) -> dict | None:
    """The aggregator's stored snapshot (what it knew at the last successful scan). Real
    aggregators keep this even when the carrier's live API is down."""
    order = _order_for(db, awb, seller_id)
    if order is None:
        return None
    ship = order["shipment"]
    return {k: ship[k] for k in ("courier", "status", "last_scan_city", "last_scan_at", "eta")}


def track(db: Database, awb: str, seller_id: str | None = None) -> dict | None:
    """Full tracking for one AWB, or None if the AWB is unknown. May raise CourierUnavailable."""
    order = _order_for(db, awb, seller_id)
    if order is None:
        return None
    ship = order["shipment"]
    down = outage_couriers()
    if "all" in down or ship["courier"].lower() in down:
        raise CourierUnavailable(f"{ship['courier']} tracking API timed out")

    picked = order["created_at"] + timedelta(days=1)
    scans = [{"at": picked, "city": "Jaipur", "event": "Picked up from seller"}]
    if ship["status"] in ("in_transit", "out_for_delivery", "delivered"):
        scans.append(
            {
                "at": ship["last_scan_at"],
                "city": ship["last_scan_city"],
                "event": {
                    "in_transit": "In transit at hub",
                    "out_for_delivery": "Out for delivery",
                    "delivered": "Delivered",
                }[ship["status"]],
            }
        )
    elif ship["status"] == "rto_in_transit":
        scans.append(
            {
                "at": ship["last_scan_at"],
                "city": ship["last_scan_city"],
                "event": "Returning to seller (RTO): delivery failed",
            }
        )
    return {
        "awb": ship["awb"],
        "courier": ship["courier"],
        "status": ship["status"],
        "eta": ship["eta"],
        "scans": scans,
    }

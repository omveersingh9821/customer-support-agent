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


def track(db: Database, awb: str) -> dict | None:
    """Full tracking for one AWB, or None if the AWB is unknown. May raise CourierUnavailable."""
    order = db.orders.find_one({"shipment.awb": awb.strip().upper()}, {"_id": 0})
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

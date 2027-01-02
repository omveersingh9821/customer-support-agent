"""Usage metering and spend caps per seller (Phase 11).

Every finished turn adds its model cost to the seller's month in `usage`:
    {seller_id, month: "2027-01", cost_inr, turns, conversations: [ids], updated_at}
(one document per seller per month: a cheap $inc, and the month's bill is one read).

Caps: `sellers.limits.monthly_inr` (default SELLER_MONTHLY_CAP_INR, ₹5,000).
  - at 80% and 100% an alert is written once per month (`alerts`), for the seller's inbox
  - at 100% the bot stops calling models for that seller: new messages go to a human
    (the store keeps working; the seller raises the cap or waits for the next month)
The check is before the model call, so one turn can overshoot by its own cost; that's the
trade-off for never reading usage inside the agent loop.
"""

import os
from datetime import UTC, datetime

from pymongo import ASCENDING
from pymongo.database import Database

ALERT_LEVELS = (0.8, 1.0)


def month_of(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m")


def default_cap_inr() -> float:
    return float(os.getenv("SELLER_MONTHLY_CAP_INR", "5000"))


def cap_inr(db: Database, seller_id: str) -> float:
    seller = db.sellers.find_one({"seller_id": seller_id}, {"limits": 1}) or {}
    return float((seller.get("limits") or {}).get("monthly_inr") or default_cap_inr())


def ensure_schema(db: Database) -> None:
    db.usage.create_index([("seller_id", ASCENDING), ("month", ASCENDING)], unique=True)
    db.alerts.create_index([("seller_id", ASCENDING), ("key", ASCENDING)], unique=True)


def usage(db: Database, seller_id: str, month: str | None = None) -> dict:
    month = month or month_of()
    doc = db.usage.find_one({"seller_id": seller_id, "month": month}, {"_id": 0}) or {}
    cap = cap_inr(db, seller_id)
    spent = round(doc.get("cost_inr", 0.0), 2)
    return {
        "seller_id": seller_id,
        "month": month,
        "cost_inr": spent,
        "turns": doc.get("turns", 0),
        "conversations": len(doc.get("conversations", [])),
        "cap_inr": cap,
        "used": round(spent / cap, 3) if cap else 0.0,
        "over_cap": cap > 0 and spent >= cap,
    }


def over_cap(db: Database, seller_id: str) -> bool:
    return usage(db, seller_id)["over_cap"]


def record(db: Database, seller_id: str, conversation_id: str, cost_inr: float) -> dict:
    """Add one finished turn. Returns the month's usage (with any new alerts)."""
    month = month_of()
    db.usage.update_one(
        {"seller_id": seller_id, "month": month},
        {
            "$inc": {"cost_inr": float(cost_inr or 0.0), "turns": 1},
            "$addToSet": {"conversations": conversation_id},
            "$set": {"updated_at": datetime.now(UTC)},
        },
        upsert=True,
    )
    now = usage(db, seller_id, month)
    now["alerts"] = _alerts(db, now)
    return now


def _alerts(db: Database, u: dict) -> list[str]:
    new = []
    for level in ALERT_LEVELS:
        if u["used"] < level:
            continue
        key = f"spend:{u['month']}:{int(level * 100)}"
        if db.alerts.find_one({"seller_id": u["seller_id"], "key": key}):
            continue
        db.alerts.insert_one(
            {
                "seller_id": u["seller_id"],
                "key": key,
                "kind": "spend",
                "level": level,
                "text": _alert_text(level, u["cap_inr"]),
                "created_at": datetime.now(UTC),
                "seen": False,
            }
        )
        new.append(key)
    return new


def _alert_text(level: float, cap: float) -> str:
    text = f"You've used {int(level * 100)}% of this month's ₹{cap:,.0f} bot budget."
    if level >= 1.0:
        text += " The bot now hands new messages to your team."
    return text

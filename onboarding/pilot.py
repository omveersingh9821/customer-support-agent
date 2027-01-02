"""Pilot tracking (Phase 11, build step 6): weekly automated resolution per seller, for the
two ticket types the pilot is judged on.

    WISMO ticket    the bot looked up an order or tracking (get_order, get_tracking, list_orders)
    returns ticket  the bot checked or requested a return/cancellation
    resolved        the Phase 8 definition: no handoff, no thumbs down

Sandbox chats (onboarding tests, the seller's own preview) are left out.
Exit criterion: pilot sellers reach 50%+ on both.

    uv run python -m onboarding.pilot            # last 7 days, every seller
"""

from datetime import UTC, datetime, timedelta

from pymongo.database import Database

WISMO = {"get_order", "get_tracking", "list_orders"}
RETURNS = {
    "check_return_eligibility",
    "request_return",
    "request_cancellation",
    "get_request_status",
}
TARGET = 0.5


def weekly(db: Database, seller_id: str, days: int = 7, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    convs = list(
        db.conversations.find(
            {
                "seller_id": seller_id,
                "created_at": {"$gte": now - timedelta(days=days)},
                "turns": {"$gt": 0},
                "channel": {"$ne": "sandbox"},
            },
            {"_id": 0, "conversation_id": 1},
        )
    )
    ids = [c["conversation_id"] for c in convs]
    tools: dict[str, set] = {i: set() for i in ids}
    for t in db.traces.find(
        {"seller_id": seller_id, "conversation_id": {"$in": ids}},
        {"conversation_id": 1, "steps.name": 1, "steps.kind": 1},
    ):
        tools[t["conversation_id"]] |= {
            s.get("name") for s in t["steps"] if s.get("kind") == "tool"
        }
    handed = {
        h["conversation_id"]
        for h in db.handoffs.find(
            {"seller_id": seller_id, "conversation_id": {"$in": ids}}, {"conversation_id": 1}
        )
    }
    down = {
        f["conversation_id"]
        for f in db.feedback.find(
            {"seller_id": seller_id, "conversation_id": {"$in": ids}, "rating": "down"}
        )
    }

    def rate(kind: set) -> dict:
        mine = [i for i in ids if tools[i] & kind]
        ok = [i for i in mine if i not in handed and i not in down]
        r = round(len(ok) / len(mine), 3) if mine else None
        return {
            "tickets": len(mine),
            "resolved": len(ok),
            "rate": r,
            "meets_target": r is not None and r >= TARGET,
        }

    return {
        "seller_id": seller_id,
        "days": days,
        "tickets": len(ids),
        "wismo": rate(WISMO),
        "returns": rate(RETURNS),
    }


def main() -> None:
    from dotenv import load_dotenv

    from store.db import get_db

    load_dotenv(".env")
    db = get_db()
    for s in db.sellers.find({"status": {"$ne": "sandbox"}}, {"seller_id": 1}):
        w = weekly(db, s["seller_id"])
        fmt = lambda x: f"{x['resolved']}/{x['tickets']} ({x['rate']:.0%})" if x["tickets"] else "-"  # noqa: E731
        print(f"{w['seller_id']:<24} WISMO {fmt(w['wismo']):<16} returns {fmt(w['returns'])}")


if __name__ == "__main__":
    main()

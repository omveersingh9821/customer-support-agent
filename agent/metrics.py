"""Product metrics per seller, and the feedback (thumbs) review queue.

A "ticket" is one conversation with at least one bot turn.

    automated resolution rate = tickets the bot finished alone
                                (no handoff, no thumbs down, last turn saved) / tickets
    handoff rate              = tickets with a handoff card / tickets
    cost per ticket           = model spend (₹) / tickets
    cost per resolved ticket  = model spend (₹) / resolved tickets   (the number that matters)
    CSAT                      = thumbs up / (thumbs up + thumbs down)
    first response time       = median time to the first word of the first reply
"""

import re
import statistics
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from pymongo.database import Database

from agent import llm

FEEDBACK_CASES = Path(__file__).resolve().parent.parent / "evals" / "from_feedback.yaml"


def seller_metrics(db: Database, days: int = 30, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    convs = list(
        db.conversations.find({"created_at": {"$gte": since}, "turns": {"$gt": 0}}, {"_id": 0})
    )
    ids = [c["conversation_id"] for c in convs]
    handed = {h["conversation_id"] for h in db.handoffs.find({"conversation_id": {"$in": ids}})}
    votes: dict[str, list[str]] = {}
    for f in db.feedback.find({"conversation_id": {"$in": ids}}):
        votes.setdefault(f["conversation_id"], []).append(f["rating"])
    rate = llm.usd_to_inr()
    out = []
    for seller in sorted({c["seller_id"] for c in convs}):
        mine = [c for c in convs if c["seller_id"] == seller]
        resolved = [
            c
            for c in mine
            if c["conversation_id"] not in handed
            and "down" not in votes.get(c["conversation_id"], [])
        ]
        cost = sum(c.get("total_cost_usd") or 0.0 for c in mine) * rate
        ups = sum(v.count("up") for c in mine for v in [votes.get(c["conversation_id"], [])])
        downs = sum(v.count("down") for c in mine for v in [votes.get(c["conversation_id"], [])])
        firsts = [c["first_response_s"] for c in mine if c.get("first_response_s") is not None]
        n = len(mine)
        out.append(
            {
                "seller_id": seller,
                "tickets": n,
                "resolved": len(resolved),
                "automated_resolution_rate": round(len(resolved) / n, 3) if n else None,
                "handoffs": sum(c["conversation_id"] in handed for c in mine),
                "handoff_rate": round(sum(c["conversation_id"] in handed for c in mine) / n, 3)
                if n
                else None,
                "cost_inr": round(cost, 2),
                "cost_per_ticket_inr": round(cost / n, 2) if n else None,
                "cost_per_resolved_inr": round(cost / len(resolved), 2) if resolved else None,
                "avg_turns": round(sum(c["turns"] for c in mine) / n, 1) if n else None,
                "thumbs_up": ups,
                "thumbs_down": downs,
                "csat": round(ups / (ups + downs), 3) if ups + downs else None,
                "first_response_s_median": round(statistics.median(firsts), 2) if firsts else None,
            }
        )
    return out


def daily(db: Database, seller_id: str, days: int = 14, now: datetime | None = None) -> list[dict]:
    """Tickets, handoffs and ₹ per day for one seller (for the dashboard's bars)."""
    now = now or datetime.now(UTC)
    rows = []
    for back in range(days - 1, -1, -1):
        start = (now - timedelta(days=back)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        convs = list(
            db.conversations.find(
                {
                    "seller_id": seller_id,
                    "created_at": {"$gte": start, "$lt": end},
                    "turns": {"$gt": 0},
                },
                {"conversation_id": 1, "total_cost_usd": 1},
            )
        )
        ids = [c["conversation_id"] for c in convs]
        rows.append(
            {
                "day": start.date().isoformat(),
                "tickets": len(convs),
                "handoffs": len(
                    db.handoffs.distinct("conversation_id", {"conversation_id": {"$in": ids}})
                ),
                "cost_inr": round(
                    sum(c.get("total_cost_usd") or 0 for c in convs) * llm.usd_to_inr(), 2
                ),
            }
        )
    return rows


# ---------------------------------------------------------------- feedback


def record_feedback(
    db: Database, conversation_id: str, seq: int, rating: str, comment: str | None = None
) -> dict:
    if rating not in ("up", "down"):
        raise ValueError("rating must be up or down")
    row = db.messages.find_one(
        {"conversation_id": conversation_id, "seq": seq, "role": "assistant"}, {"_id": 0}
    )
    if not row:
        raise LookupError("no bot reply with that sequence number")
    doc = {
        "seller_id": row["seller_id"],
        "conversation_id": conversation_id,
        "seq": seq,
        "rating": rating,
        "comment": (comment or "").strip()[:500] or None,
        "status": "new" if rating == "down" else "ok",
        "created_at": datetime.now(UTC),
    }
    # one vote per reply: the latest click wins
    db.feedback.update_one(
        {"conversation_id": conversation_id, "seq": seq}, {"$set": doc}, upsert=True
    )
    return doc


def review_queue(db: Database, seller_id: str | None = None, limit: int = 50) -> list[dict]:
    """Thumbs-down replies waiting for a person, with the question that led to each."""
    query = {"status": "new", **({"seller_id": seller_id} if seller_id else {})}
    out = []
    for f in db.feedback.find(query, {"_id": 0}).sort("created_at", -1).limit(limit):
        asked = db.messages.find_one(
            {
                "conversation_id": f["conversation_id"],
                "seq": {"$lt": f["seq"]},
                "role": "user",
                "kind": "message",
            },
            sort=[("seq", -1)],
        )
        reply = db.messages.find_one({"conversation_id": f["conversation_id"], "seq": f["seq"]})
        out.append({**f, "question": asked and asked["text"], "reply": reply and reply["text"]})
    return out


def triage(db: Database, conversation_id: str, seq: int, action: str) -> dict:
    """dismiss, or add_to_evals: the chat up to that reply becomes a DRAFT eval case."""
    if action not in ("dismiss", "add_to_evals"):
        raise ValueError("action must be dismiss or add_to_evals")
    f = db.feedback.find_one({"conversation_id": conversation_id, "seq": seq})
    if not f:
        raise LookupError("no feedback for that reply")
    case_id = None
    if action == "add_to_evals":
        turns = [
            m["text"]
            for m in db.messages.find(
                {
                    "conversation_id": conversation_id,
                    "seq": {"$lt": seq},
                    "role": "user",
                    "kind": "message",
                }
            ).sort("seq", 1)
        ]
        reply = db.messages.find_one({"conversation_id": conversation_id, "seq": seq})["text"]
        case_id = "fb-" + re.sub(r"\W", "", conversation_id)[-6:] + f"-{seq}"
        cases = yaml.safe_load(FEEDBACK_CASES.read_text()) if FEEDBACK_CASES.exists() else None
        cases = [c for c in (cases or []) if c["id"] != case_id]
        cases.append(
            {
                "id": case_id,
                "draft": True,  # skipped by the suite until a person writes the expectations
                "category": "feedback",
                "why": f"Thumbs down: {f.get('comment') or 'no comment'}. "
                f"Bad reply was: {reply[:300]}",
                "turns": turns,
                "include": [],
                "exclude": [],
            }
        )
        FEEDBACK_CASES.write_text(
            "# Drafts from thumbs-down feedback. Write include/exclude, then delete `draft`.\n"
            + yaml.safe_dump(cases, allow_unicode=True, sort_keys=False)
        )
    db.feedback.update_one({"_id": f["_id"]}, {"$set": {"status": action, "case_id": case_id}})
    return {"status": action, "case_id": case_id}

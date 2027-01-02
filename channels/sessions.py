"""Who is talking: a channel user (WhatsApp number or widget session) -> their chat.

One open conversation per (seller, channel, user). A new one starts when the last one was
ended, or after 24 hours of silence: the same rule as WhatsApp's customer service window,
and long enough that a shopper who comes back in the evening continues the same chat.
Across chats, the Phase 7 profile (after verification) is what remembers the shopper.
"""

from datetime import timedelta

from pymongo.database import Database

from agent import chat
from store.chats import now

WINDOW = timedelta(hours=24)


def ensure_schema(db: Database) -> None:
    db.channel_sessions.create_index(
        [("seller_id", 1), ("channel", 1), ("user_key", 1)], unique=True
    )


def conversation_for(db: Database, seller_id: str, channel: str, user_key: str) -> str:
    """The conversation this user's next message belongs to (created if needed)."""
    ensure_schema(db)
    key = {"seller_id": seller_id, "channel": channel, "user_key": user_key}
    session = db.channel_sessions.find_one(key)
    if session and session.get("conversation_id"):  # touch() may have made it without one
        conversation = db.conversations.find_one(
            {"conversation_id": session["conversation_id"]}, {"ended_at": 1}
        )
        fresh = session.get("last_inbound_at") is None or (
            now() - _aware(session["last_inbound_at"]) < WINDOW
        )
        if conversation and fresh and not conversation.get("ended_at"):
            return session["conversation_id"]
    conversation, _ = chat.start_or_load(db, None, seller_id, channel=channel)
    db.channel_sessions.update_one(
        key, {"$set": {"conversation_id": conversation["conversation_id"]}}, upsert=True
    )
    return conversation["conversation_id"]


def touch(db: Database, seller_id: str, channel: str, user_key: str) -> None:
    """The user just wrote to us: the 24-hour window (re)starts now."""
    db.channel_sessions.update_one(
        {"seller_id": seller_id, "channel": channel, "user_key": user_key},
        {"$set": {"last_inbound_at": now()}},
        upsert=True,
    )


def in_window(db: Database, seller_id: str, user_key: str) -> bool:
    """May we send this WhatsApp user a free-form message (not a template)?"""
    session = db.channel_sessions.find_one(
        {"seller_id": seller_id, "channel": "whatsapp", "user_key": user_key}
    )
    return bool(session) and now() - _aware(session.get("last_inbound_at")) < WINDOW


def user_of(db: Database, conversation_id: str) -> dict | None:
    return db.channel_sessions.find_one({"conversation_id": conversation_id}, {"_id": 0})


def _aware(t):
    """mongomock returns naive datetimes; treat them as UTC."""
    from datetime import UTC, datetime

    if t is None:
        return datetime(1970, 1, 1, tzinfo=UTC)
    return t if t.tzinfo else t.replace(tzinfo=UTC)

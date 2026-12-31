"""Conversations and messages, stored in MongoDB.

  conversations {conversation_id, seller_id, channel, system_prompt, model, effort,
                 title, turns, total_input_tokens, total_output_tokens, total_cost_usd,
                 last_context_tokens, created_at, updated_at}
  messages      {conversation_id, seller_id, seq, role, text, content, tokens,
                 input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                 cost_usd, cost_inr, model, stop_reason, latency_s, request_id, created_at}

Why two collections instead of embedding messages in the conversation document:
a conversation can grow without limit (MongoDB caps a document at 16 MB), and we
often want "messages across all conversations" (cost reports, evals in Phase 8).

Why the conversation stores its rendered system prompt, model and effort:
these are FROZEN for the life of a conversation. Changing the system prompt or
model mid-conversation breaks prompt caching, and on Opus 5.5 it also invalidates
the model's earlier thinking blocks (preserved thinking). If the seller edits
their tone, new conversations pick it up; existing ones keep what they started with.

Why assistant messages keep `content` (the raw API blocks) as well as `text`:
the next request must replay the assistant turn exactly as the API returned it,
thinking blocks and signatures included. `text` is only for display.
"""

import uuid
from datetime import UTC, datetime

from pymongo import ASCENDING, DESCENDING
from pymongo.database import Database

NO_ID = {"_id": 0}


def now() -> datetime:
    return datetime.now(UTC)


def ensure_chat_schema(db: Database) -> None:
    db.conversations.create_index("conversation_id", unique=True)
    db.conversations.create_index([("seller_id", ASCENDING), ("updated_at", DESCENDING)])
    # (conversation_id, seq) is unique: two writers can't both save "message 5".
    db.messages.create_index([("conversation_id", ASCENDING), ("seq", ASCENDING)], unique=True)
    db.messages.create_index([("seller_id", ASCENDING), ("created_at", DESCENDING)])


def create_conversation(
    db: Database, seller_id: str, system_prompt: str, model: str, effort: str, channel: str = "web"
) -> dict:
    conversation = {
        "conversation_id": "conv_" + uuid.uuid4().hex[:16],
        "seller_id": seller_id,
        "channel": channel,
        "system_prompt": system_prompt,
        "model": model,
        "effort": effort,
        "title": None,
        "turns": 0,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_cost_usd": 0.0,
        "last_context_tokens": 0,
        "created_at": now(),
        "updated_at": now(),
    }
    db.conversations.insert_one(dict(conversation))
    return conversation


def get_conversation(db: Database, conversation_id: str) -> dict | None:
    return db.conversations.find_one({"conversation_id": conversation_id}, NO_ID)


def list_conversations(db: Database, seller_id: str | None = None, limit: int = 30) -> list[dict]:
    query = {"seller_id": seller_id} if seller_id else {}
    projection = {"_id": 0, "system_prompt": 0}
    cursor = db.conversations.find(query, projection).sort("updated_at", DESCENDING)
    return list(cursor.limit(limit))


def get_messages(db: Database, conversation_id: str) -> list[dict]:
    cursor = db.messages.find({"conversation_id": conversation_id}, NO_ID)
    return list(cursor.sort("seq", ASCENDING))


def save_turn(db: Database, conversation: dict, user_row: dict, assistant_row: dict) -> None:
    """Append one user message and its reply, and update the conversation's running totals.

    Both rows are written together, after the reply has fully arrived, so history never
    holds a question without its answer.
    """
    conversation_id = conversation["conversation_id"]
    last = db.messages.find_one(
        {"conversation_id": conversation_id}, {"seq": 1}, sort=[("seq", DESCENDING)]
    )
    seq = (last["seq"] + 1) if last else 1
    stamp = now()
    rows = []
    for offset, row in enumerate((user_row, assistant_row)):
        rows.append(
            {
                **row,
                "conversation_id": conversation_id,
                "seller_id": conversation["seller_id"],
                "seq": seq + offset,
                "created_at": stamp,
            }
        )
    db.messages.insert_many(rows)

    update: dict = {
        "$inc": {
            "turns": 1,
            "total_input_tokens": assistant_row["context_tokens"],
            "total_output_tokens": assistant_row["output_tokens"],
            "total_cost_usd": assistant_row["cost_usd"] or 0.0,
        },
        "$set": {"updated_at": stamp, "last_context_tokens": assistant_row["context_tokens"]},
    }
    if not conversation.get("title"):
        update["$set"]["title"] = user_row["text"][:60]
    db.conversations.update_one({"conversation_id": conversation_id}, update)

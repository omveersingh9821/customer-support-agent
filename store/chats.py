"""Conversations and messages, stored in MongoDB.

  conversations {conversation_id, seller_id, channel, system_prompt, model, effort,
                 title, turns, total_input_tokens, total_output_tokens, total_cost_usd,
                 last_context_tokens, created_at, updated_at}
  messages      {conversation_id, seller_id, seq, role, kind, text, content, tokens,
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

Phase 2: one turn can be several rows. `kind` says which:
  message      the shopper's text or the agent's final reply (shown in the chat)
  tool_call    an assistant step that asked for tools (replayed, not shown)
  tool_result  our answers to those tools, sent as a user message (replayed, not shown)
Every row is replayed to the API in order; only `message` rows are displayed.

Phase 5 adds two kinds:
  store_update  a system message placed right after the shopper's message, carrying news
                the shopper hasn't been told (a seller approved a return, a human agent's
                messages). Replayed like every other row, so history stays append-only.
  human_thread  role "thread": messages while a human agent has the chat. NOT sent to the
                model as they are; they reach it later inside a store_update.
  traces        {conversation_id, turn, end, steps: [model and tool steps]}

Why assistant messages keep `content` (the raw API blocks) as well as `text`:
the next request must replay the assistant turn exactly as the API returned it,
thinking blocks and signatures included. `text` is only for display.
"""

import uuid
from datetime import UTC, datetime

from pymongo import ASCENDING, DESCENDING
from pymongo.database import Database

NO_ID = {"_id": 0}


def mask_obj(value):
    from agent.guards import mask_obj as _mask

    return _mask(value)


def now() -> datetime:
    return datetime.now(UTC)


def ensure_chat_schema(db: Database) -> None:
    db.conversations.create_index("conversation_id", unique=True)
    db.conversations.create_index([("seller_id", ASCENDING), ("updated_at", DESCENDING)])
    # (conversation_id, seq) is unique: two writers can't both save "message 5".
    db.messages.create_index([("conversation_id", ASCENDING), ("seq", ASCENDING)], unique=True)
    db.messages.create_index([("seller_id", ASCENDING), ("created_at", DESCENDING)])
    db.traces.create_index([("conversation_id", ASCENDING), ("turn", ASCENDING)])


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


def save_turn(db: Database, conversation: dict, rows: list[dict], totals: dict) -> None:
    """Append one whole turn and update the conversation's running totals.

    A turn is the shopper's message, then every agent step (assistant tool calls and
    our tool results), then the final reply. All rows are written together, after the
    turn finished, so history never holds a tool call without its result.

    totals: {"context_tokens", "input_tokens", "output_tokens", "cost_usd"} for the turn.
    """
    conversation_id = conversation["conversation_id"]
    stamp = append_rows(db, conversation, rows)

    update: dict = {
        "$inc": {
            "turns": 1,
            "total_input_tokens": totals["input_tokens"],
            "total_output_tokens": totals["output_tokens"],
            "total_cost_usd": totals["cost_usd"] or 0.0,
        },
        "$set": {"updated_at": stamp, "last_context_tokens": totals["context_tokens"]},
    }
    if not conversation.get("title"):
        update["$set"]["title"] = rows[0]["text"][:60]
    db.conversations.update_one({"conversation_id": conversation_id}, update)


def append_rows(db: Database, conversation: dict, rows: list[dict]) -> datetime:
    """Append rows with the next sequence numbers (no totals: see save_turn)."""
    conversation_id = conversation["conversation_id"]
    last = db.messages.find_one(
        {"conversation_id": conversation_id}, {"seq": 1}, sort=[("seq", DESCENDING)]
    )
    seq = (last["seq"] + 1) if last else 1
    stamp = now()
    db.messages.insert_many(
        [
            {
                "epoch": conversation.get("epoch", 0),  # Phase 7: which context it belongs to
                **row,
                "conversation_id": conversation_id,
                "seller_id": conversation["seller_id"],
                "seq": seq + offset,
                "created_at": stamp,
            }
            for offset, row in enumerate(rows)
        ]
    )
    db.conversations.update_one(
        {"conversation_id": conversation_id}, {"$set": {"updated_at": stamp}}
    )
    return stamp


def append_thread(db: Database, conversation: dict, sender: str, text: str) -> None:
    """A message while a human has the chat: 'shopper' or 'agent'. Not sent to the model."""
    append_rows(
        db,
        conversation,
        [{"role": "thread", "kind": "human_thread", "from": sender, "text": text, "noted": False}],
    )


def last_reply_seq(db: Database, conversation_id: str) -> int | None:
    row = db.messages.find_one(
        {"conversation_id": conversation_id, "role": "assistant", "kind": "message"},
        {"seq": 1},
        sort=[("seq", DESCENDING)],
    )
    return row and row["seq"]


def save_trace(db: Database, conversation: dict, turn: int, end: str, trace: list[dict]) -> None:
    """Every step of one turn (model calls and tool calls), for debugging and the console."""
    db.traces.insert_one(
        {
            "conversation_id": conversation["conversation_id"],
            "seller_id": conversation["seller_id"],
            "turn": turn,
            "end": end,
            "steps": mask_obj(trace),  # traces are logs: no raw phones or addresses
            "created_at": now(),
        }
    )


def get_traces(db: Database, conversation_id: str) -> list[dict]:
    cursor = db.traces.find({"conversation_id": conversation_id}, NO_ID)
    return list(cursor.sort("turn", ASCENDING))


MAX_PHOTO_BYTES, MAX_PHOTOS = 2_000_000, 5


def save_photo(
    db: Database, conversation_id: str, name: str, content_type: str, data: bytes
) -> int:
    """A shopper's photo (damage proof), from the web widget or WhatsApp. Returns the count."""
    from bson import Binary

    if not (content_type or "").startswith("image/"):
        raise ValueError("Only images can be attached.")
    if len(data) > MAX_PHOTO_BYTES:
        raise ValueError("Images must be under 2 MB.")
    if db.chat_photos.count_documents({"conversation_id": conversation_id}) >= MAX_PHOTOS:
        raise ValueError("At most 5 photos per chat.")
    conversation = get_conversation(db, conversation_id)
    if conversation is None:
        raise LookupError(f"Conversation {conversation_id} not found")
    db.chat_photos.insert_one(
        {
            "seller_id": conversation["seller_id"],  # Phase 11: every tenant row is scoped
            "conversation_id": conversation_id,
            "name": name,
            "type": content_type,
            "size": len(data),
            "data": Binary(data),
            "created_at": now(),
        }
    )
    return db.chat_photos.count_documents({"conversation_id": conversation_id})

"""The web widget channel (Phase 10): one <script> tag on the seller's site.

The widget keeps a random session ID in the shopper's browser; the server maps it to one
conversation (channels/sessions.py), so a page reload continues the same chat.

The widget is public, so only shopper-safe fields leave the server: reply text, whether a
human has the chat, and simple progress ("Looking that up..."). Tool traces, costs, model
names and store internals stay in the console.
"""

import re
from collections.abc import Iterator

from pymongo.database import Database

from agent import chat
from channels import notify, sessions

SESSION = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


class WidgetError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def check(db: Database, seller_id: str, session: str, origin: str | None) -> None:
    seller = db.sellers.find_one({"seller_id": seller_id}, {"widget": 1, "status": 1})
    if seller is None:
        raise WidgetError("Unknown seller", 404)
    if seller.get("status") == "sandbox":  # Phase 11: not live yet (the portal has a preview)
        raise WidgetError("This store's chat isn't live yet", 403)
    allowed = (seller.get("widget") or {}).get("allowed_origins")
    if allowed and origin not in allowed:  # a seller can lock the widget to their own site
        raise WidgetError("This site may not use this seller's chat", 403)
    if not SESSION.match(session or ""):
        raise WidgetError("Bad session ID")


def events(
    db: Database, seller_id: str, session: str, message: str, done_sink: list | None = None
) -> Iterator[dict]:
    """The agent's events, filtered to what a shopper may see. `done_sink` (evals only)
    receives the unfiltered final event, so graders can still read the trace."""
    conversation_id = sessions.conversation_for(db, seller_id, "web", session)
    sessions.touch(db, seller_id, "web", session)
    for event in chat.stream_reply(db, message, conversation_id, seller_id):
        t = event["type"]
        if t == "start":
            yield {"type": "start"}
        elif t == "delta":
            yield {"type": "delta", "text": event["text"]}
        elif t == "tool_call":
            yield {"type": "status", "text": "Looking that up…"}
        elif t == "replace":  # the output guard replaced a draft: clear it on screen
            yield {"type": "retract"}
        elif t == "done":
            if done_sink is not None:
                done_sink.append(event)
            yield {
                "type": "done",
                "reply": event.get("reply") or "",
                "with_human": bool(event.get("with_human")),
                "handed_off": bool(event.get("handoff")),
            }


def history(db: Database, seller_id: str, session: str) -> dict:
    """What the widget shows on load: this chat's messages, store updates, human replies."""
    s = db.channel_sessions.find_one(
        {"seller_id": seller_id, "channel": "web", "user_key": session}
    )
    if not s:
        return {"messages": []}
    cid, out = s["conversation_id"], []
    for row in db.messages.find(
        {"conversation_id": cid, "kind": {"$in": ["message", "human_thread"]}}, {"_id": 0}
    ).sort("seq", 1):
        if row["kind"] == "human_thread":
            role = "agent" if row.get("from") == "agent" else "user"
            out.append({"id": f"t{row['seq']}", "role": role, "text": row["text"]})
        elif row["role"] in ("user", "assistant") and row.get("text"):
            out.append({"id": f"m{row['seq']}", "role": row["role"], "text": row["text"]})
    for u in db.store_updates.find({"conversation_id": cid}).sort("created_at", 1):
        out.append({"id": f"u{u['_id']}", "role": "update", "text": notify.shopper_text(db, u)})
    return {"messages": out, "conversation_id": cid}

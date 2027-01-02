"""The WhatsApp worker (Phase 10): takes queued messages, runs the agent, sends replies.

Why a queue: Meta wants a quick 200 to every webhook and retries (for up to 36 hours)
when it doesn't get one. A model turn takes seconds, so the webhook only stores the
message and this worker does the slow part.

Safety properties:
- A message is processed once: claiming flips status queued -> processing atomically.
- A crashed job is picked up again when its lease runs out (at most 3 attempts).
- A reply is sent once: each part has a key (reply:<message id>:<part>) with a unique
  index in wa_outbox, so a retried job can't send it twice.
- Messages a shopper sends in a quick burst are answered together, in order.

Run it inside the API (it starts with the server) or alone: python -m channels.worker
"""

import logging
import threading
import time
from datetime import timedelta

from pymongo import ReturnDocument
from pymongo.database import Database

from agent import chat, workflow
from channels import notify, sessions, voice
from channels.base import split_message, to_whatsapp_markup
from channels.whatsapp import SendError, WhatsAppClient, ensure_schema
from store import chats
from store.chats import now

log = logging.getLogger(__name__)

LEASE = timedelta(minutes=3)
MAX_ATTEMPTS = 3


def claim(db: Database) -> dict | None:
    return db.wa_inbound.find_one_and_update(
        {
            "$or": [
                {"status": "queued", "retry_at": {"$exists": False}},
                {"status": "queued", "retry_at": {"$lte": now()}},
                {"status": "processing", "lease_until": {"$lt": now()}},  # a crashed job
            ]
        },
        {"$set": {"status": "processing", "lease_until": now() + LEASE}, "$inc": {"attempts": 1}},
        sort=[("received_at", 1)],
        return_document=ReturnDocument.AFTER,
    )


def process_pending(db: Database, limit: int = 50) -> int:
    ensure_schema(db)
    done = 0
    while done < limit and (item := claim(db)):
        try:
            result = process(db, item)
            db.wa_inbound.update_one(
                {"_id": item["_id"]}, {"$set": {"status": "done", "result": result}}
            )
        except Exception as e:  # noqa: BLE001 - one bad message must not stop the worker
            log.exception("WhatsApp message %s failed", item["message_id"])
            final = item["attempts"] >= MAX_ATTEMPTS
            db.wa_inbound.update_one(
                {"_id": item["_id"]},
                {
                    "$set": {
                        "status": "failed" if final else "queued",
                        "error": str(e)[:300],
                        # back off: 10 s, then 20 s, so a provider blip can pass
                        "retry_at": now() + timedelta(seconds=10 * item["attempts"]),
                    }
                },
            )
            if final:
                _say(
                    db,
                    item,
                    "Sorry, something went wrong on our side. Our support team "
                    "will reply to you here.",
                    "error",
                )
        done += 1
    return done


def _say(db: Database, item: dict, text: str, tag: str = "reply") -> list[str]:
    """Send text to the user who wrote this item, split into WhatsApp-sized parts."""
    client, parts = WhatsAppClient(db, item["seller_id"]), []
    for i, part in enumerate(split_message(to_whatsapp_markup(text))):
        client.text(f"{tag}:{item['message_id']}:{i}", item["user_key"], part)
        parts.append(part)
    return parts


def _is_approver(db: Database, seller_id: str, user_key: str) -> bool:
    seller = db.sellers.find_one({"seller_id": seller_id}, {"whatsapp": 1}) or {}
    return user_key in ((seller.get("whatsapp") or {}).get("approvers") or [])


def process(db: Database, item: dict) -> dict:
    sessions.touch(db, item["seller_id"], "whatsapp", item["user_key"])
    if _is_approver(db, item["seller_id"], item["user_key"]):
        return seller_command(db, item)

    text = (item.get("text") or "").strip()
    kind, button = item["kind"], item.get("button_id") or ""
    if kind == "button" and button.startswith("cod_confirm:"):
        order_id = button.split(":", 1)[1]
        db.cod_confirmations.update_one(
            {"seller_id": item["seller_id"], "order_id": order_id},
            {"$set": {"status": "confirmed", "answered_at": now()}},
            upsert=True,
        )
        return {
            "sent": _say(
                db, item, f"Thank you! Your order {order_id} is confirmed and will ship soon."
            )
        }
    if kind == "button" and button.startswith("cod_cancel:"):
        order_id = button.split(":", 1)[1]
        db.cod_confirmations.update_one(
            {"seller_id": item["seller_id"], "order_id": order_id},
            {"$set": {"status": "cancel_asked", "answered_at": now()}},
            upsert=True,
        )
        text = f"Please cancel my order {order_id}."
    if kind == "audio":
        try:
            audio, mime = WhatsAppClient(db, item["seller_id"]).media(item["media_id"])
            text = voice.transcribe(audio, item.get("media_type") or mime)
        except Exception as e:  # noqa: BLE001
            log.warning("voice note failed: %s", e)
            text = ""
        db.wa_inbound.update_one({"_id": item["_id"]}, {"$set": {"transcript": text}})
        if not text:
            return {
                "sent": _say(
                    db,
                    item,
                    "Sorry, I couldn't hear that voice note. Could you type your question?",
                )
            }
    conversation_id = sessions.conversation_for(db, item["seller_id"], "whatsapp", item["user_key"])
    if kind == "image":
        try:
            data, mime = WhatsAppClient(db, item["seller_id"]).media(item["media_id"])
            chats.save_photo(db, conversation_id, f"{item['message_id']}.jpg", mime, data)
        except (ValueError, SendError) as e:
            return {"sent": _say(db, item, f"I couldn't save that photo: {e}")}
        text = text or "[The shopper sent a photo]"
    if kind == "unsupported" or not text:
        return {
            "sent": _say(
                db, item, "I can read text messages, photos and voice notes. How can I help?"
            )
        }

    # A burst of messages sent before we answered: answer them together, in order.
    merged = []
    if kind == "text":
        for other in db.wa_inbound.find(
            {
                "seller_id": item["seller_id"],
                "user_key": item["user_key"],
                "status": "queued",
                "kind": "text",
                "received_at": {"$gte": item["received_at"]},
            }
        ).sort("received_at", 1):
            got = db.wa_inbound.update_one(
                {"_id": other["_id"], "status": "queued"},
                {"$set": {"status": "merged", "merged_into": item["message_id"]}},
            )
            if got.modified_count:
                merged.append(other["message_id"])
                text += "\n" + other["text"]
    if kind == "audio":
        text = f"(voice note) {text}"

    r = chat.run_turn(db, text, conversation_id, item["seller_id"])
    sent = []
    if r.get("reply") and not r.get("with_human"):
        sent = _say(db, item, r["reply"])
    notify.push_updates(db)
    keep = (
        "conversation_id",
        "reply",
        "saved",
        "handoff",
        "with_human",
        "route",
        "latency_s",
        "first_token_s",
    )
    return {
        **{k: r[k] for k in keep if r.get(k) is not None},  # absent stays absent, not None
        "text": text,
        "merged": merged,
        "sent": sent,
        "cost_inr": r.get("cost_inr") or 0.0,
        "steps": r.get("steps") or 0,
        "trace": r.get("trace") or [],
    }


def seller_command(db: Database, item: dict) -> dict:
    """An approver's message: a button press, or "approve ACT-1234" / "reject ACT-1234 reason"."""
    button, text = item.get("button_id") or "", (item.get("text") or "").strip()
    verb = action_id = note = None
    if ":" in button:
        verb, action_id = button.split(":", 1)
    elif text and text.split(maxsplit=1)[0].lower() in ("approve", "reject"):
        parts = text.split(maxsplit=2)
        verb, action_id = parts[0].lower(), parts[1].upper() if len(parts) > 1 else None
        note = parts[2] if len(parts) > 2 else None
    if verb not in ("approve", "reject") or not action_id:
        return {
            "sent": _say(
                db,
                item,
                "Use the Approve / Reject buttons, or type "
                '"approve ACT-1234" or "reject ACT-1234 reason".',
            )
        }
    action = db.pending_actions.find_one({"action_id": action_id, "seller_id": item["seller_id"]})
    if action is None:
        return {"sent": _say(db, item, f"I can't find request {action_id}.")}
    try:
        workflow.decide_action(
            db,
            action_id,
            verb == "approve",
            by=f"seller:whatsapp:{item['user_key']}",
            note=note or ("Approved on WhatsApp" if verb == "approve" else None),
        )
    except workflow.DecisionError as e:
        return {"sent": _say(db, item, f"Nothing changed: {e}.")}
    final = workflow.get_action(db, action_id)
    sent = _say(db, item, f"Done: {action_id} is now {final['status']}.")
    notify.push_updates(db)  # the shopper hears at once
    return {"decision": verb, "action_id": action_id, "status": final["status"], "sent": sent}


def run_forever(db: Database, stop: threading.Event, idle_s: float = 0.5) -> None:
    while not stop.is_set():
        try:
            busy = process_pending(db) + notify.push_updates(db)
        except Exception:  # noqa: BLE001
            log.exception("worker loop error")
            busy = 0
        if not busy:
            stop.wait(idle_s)


def start_in_background(db: Database) -> threading.Event:
    stop = threading.Event()
    threading.Thread(target=run_forever, args=(db, stop), daemon=True, name="wa-worker").start()
    return stop


if __name__ == "__main__":
    from dotenv import load_dotenv

    from store.db import get_db

    load_dotenv()
    logging.basicConfig(level=logging.INFO)
    print("WhatsApp worker running (Ctrl+C to stop)")
    stop = threading.Event()
    try:
        run_forever(get_db(), stop)
    except KeyboardInterrupt:
        stop.set()
        time.sleep(0.1)

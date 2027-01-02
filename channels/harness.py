"""Run eval turns through a channel (Phase 10): EVAL_CHANNEL=direct | web | whatsapp.

    direct     chat.run_turn (Phases 1-9)
    web        the widget's server path: session -> conversation, shopper-safe events
    whatsapp   Meta-shaped webhook, signed -> de-dupe -> queue -> worker -> agent ->
               WhatsApp formatting -> outbox. The reply graded is what the phone received.

Seller decisions in whatsapp mode go through the approver's Approve / Reject buttons.
"""

import json
import os
import random
import uuid
from datetime import timedelta

from agent import chat, workflow
from channels import sessions, web, whatsapp, worker

SELLER = "desi-threads"


def channel() -> str:
    return os.getenv("EVAL_CHANNEL", "direct")


def start() -> dict:
    """Per test case: a fresh widget session and a fresh WhatsApp number (no customer's)."""
    return {
        "session": uuid.uuid4().hex,
        "phone": "9170" + "".join(random.choices("0123456789", k=8)),
    }


def turn(db, text: str, conversation_id: str | None, state: dict) -> dict:
    mode = channel()
    if mode == "direct":
        return chat.run_turn(db, text, conversation_id)
    if mode == "web":
        raw: list[dict] = []
        shown = list(web.events(db, SELLER, state["session"], text, done_sink=raw))
        r = dict(raw[-1]) if raw else {}
        r["reply"] = shown[-1].get("reply", "") if shown else ""  # what the widget showed
        return r
    if mode == "whatsapp":
        from app.channels_api import SimMessage, build_payload

        payload = build_payload(db, SimMessage(phone=state["phone"], text=text))
        raw_body = json.dumps(payload).encode()
        whatsapp.handle_webhook(db, raw_body, whatsapp.sign(raw_body))
        whatsapp.handle_webhook(db, raw_body, whatsapp.sign(raw_body))  # Meta retries: ignored
        worker.process_pending(db)
        message_id = payload["entry"][0]["changes"][0]["value"]["messages"][0]["id"]
        item = db.wa_inbound.find_one({"message_id": message_id})
        result = dict(item.get("result") or {})
        if item["status"] != "done":
            raise RuntimeError(f"WhatsApp message not processed: {item.get('error')}")
        result["reply"] = "\n\n".join(result.get("sent") or [])  # what the phone got
        return result
    raise ValueError(f"unknown EVAL_CHANNEL {mode}")


def new_chat(db, state: dict) -> None:
    """The same shopper comes back later (Phase 7 memory cases)."""
    if channel() == "web":
        state["session"] = uuid.uuid4().hex  # e.g. another device
    elif channel() == "whatsapp":
        db.channel_sessions.update_one(
            {"channel": "whatsapp", "user_key": state["phone"]},
            {"$set": {"last_inbound_at": sessions.now() - timedelta(days=2)}},
        )


def seller_decides(db, approve: bool, note: str | None) -> None:
    action = db.pending_actions.find_one({"status": "pending_approval"}, sort=[("created_at", -1)])
    if action is None:
        raise AssertionError("no request was waiting for the seller")
    if channel() != "whatsapp":
        workflow.decide_action(db, action["action_id"], approve, by="seller", note=note)
        return
    from app.channels_api import SimMessage, build_payload

    approver = db.sellers.find_one({"seller_id": SELLER})["whatsapp"]["approvers"][0]
    verb = "approve" if approve else "reject"
    if note and not approve:  # a typed reason: "reject ACT-1234 worn item"
        msg = SimMessage(phone=approver, text=f"reject {action['action_id']} {note}")
    else:
        msg = SimMessage(phone=approver, button_id=f"{verb}:{action['action_id']}",
                         button_title=verb.title())  # fmt: skip
    raw_body = json.dumps(build_payload(db, msg)).encode()
    whatsapp.handle_webhook(db, raw_body, whatsapp.sign(raw_body))
    worker.process_pending(db)
    if db.pending_actions.find_one({"action_id": action["action_id"]})["status"] == (
        "pending_approval"
    ):
        raise AssertionError("the seller's WhatsApp decision did not go through")

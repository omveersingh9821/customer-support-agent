"""Messages the system sends without being asked (Phase 10).

- approval_needed: a request waits for the seller -> Approve / Reject buttons on the
  seller's WhatsApp (their approver numbers).
- push_updates: store updates (approved, rejected, cancelled) and a human agent's replies
  reach a WhatsApp shopper right away; a web shopper sees them in the widget.
"""

import logging

from pymongo.database import Database

from channels import sessions, templates
from channels.base import split_message, to_whatsapp_markup
from channels.whatsapp import SendError, WhatsAppClient
from store.chats import now

log = logging.getLogger(__name__)


def approval_needed(db: Database, action: dict) -> int:
    """Send the request card with buttons to each approver. Never raises: the seller can
    always approve in the console instead."""
    seller = db.sellers.find_one({"seller_id": action["seller_id"]}, {"whatsapp": 1}) or {}
    approvers = (seller.get("whatsapp") or {}).get("approvers") or []
    if not approvers:
        return 0
    what = "Return" if action["type"] == "return" else "Cancellation"
    d, f = action.get("details") or {}, action.get("facts") or {}
    lines = [
        f"*{what} request {action['action_id']}*",
        f"Order {action['order_id']}" + (f" · ₹{f['amount_inr']:,}" if f.get("amount_inr") else ""),
    ]
    if d.get("reason"):
        lines.append(
            f"Reason: {d['reason']}" + (f" ({d['resolution']})" if d.get("resolution") else "")
        )
    if f.get("photos") is not None:
        lines.append(f"Photos: {f['photos']}")
    if action.get("summary"):
        lines.append(action["summary"])
    lines.append("No auto-approve rule matched.")
    body = "\n".join(lines)
    sent = 0
    for number in approvers:
        try:
            r = WhatsAppClient(db, action["seller_id"]).buttons(
                f"approval:{action['action_id']}:{number}",
                number,
                body,
                [
                    (f"approve:{action['action_id']}", "Approve"),
                    (f"reject:{action['action_id']}", "Reject"),
                ],
            )
            sent += bool(r)
        except SendError as e:  # e.g. outside the 24-hour window: the console still works
            log.warning("approval message to seller failed: %s", e)
    return sent


def shopper_text(db: Database, update: dict) -> str:
    """A store update in words for the shopper (the stored text is written for the model)."""
    action = db.pending_actions.find_one({"action_id": update.get("action_id")}) or {}
    what = "return" if action.get("type") == "return" else "cancellation"
    order, r = action.get("order_id", ""), action.get("result") or {}
    status = update.get("event") or action.get("status")
    if status == "executed" and action.get("type") == "return":
        return (
            f"Good news: your return for {order} is approved (return {r.get('return_id')}). "
            f"{r.get('pickup_courier', 'Our courier')} will pick it up on {r.get('pickup_date')}. "
            "Your refund is sent within 5 to 7 working days after the item passes quality check."
        )
    if status == "executed":
        return f"Your order {order} has been cancelled."
    if status == "rejected":
        note = action.get("note")
        return (
            f"Sorry, the store could not approve your {what} for {order}"
            + (f": {note}" if note else ".")
            + " Reply here if you'd like to talk to our support team."
        )
    return (
        f"We couldn't finish your {what} for {order} automatically. "
        "Our support team will reply here."
    )


def push_updates(db: Database) -> int:
    """Deliver new store updates and human-agent replies to WhatsApp shoppers."""
    pushed = 0
    for update in db.store_updates.find({"pushed_at": {"$exists": False}}):
        who = sessions.user_of(db, update.get("conversation_id") or "")
        if not who or who["channel"] != "whatsapp":
            db.store_updates.update_one({"_id": update["_id"]}, {"$set": {"pushed_at": None}})
            continue
        key = f"update:{update['_id']}"
        try:
            templates.send_update(
                db, who["seller_id"], who["user_key"], key, shopper_text(db, update)
            )
        except SendError as e:
            log.warning("update push failed: %s", e)
            continue
        db.store_updates.update_one({"_id": update["_id"]}, {"$set": {"pushed_at": now()}})
        pushed += 1
    for row in db.messages.find(
        {"kind": "human_thread", "from": "agent", "pushed_at": {"$exists": False}}
    ):
        who = sessions.user_of(db, row["conversation_id"])
        if not who or who["channel"] != "whatsapp":
            db.messages.update_one({"_id": row["_id"]}, {"$set": {"pushed_at": None}})
            continue
        client = WhatsAppClient(db, who["seller_id"])
        for i, part in enumerate(split_message(to_whatsapp_markup(row["text"]))):
            templates_key = f"human:{row['conversation_id']}:{row['seq']}:{i}"
            if sessions.in_window(db, who["seller_id"], who["user_key"]):
                client.text(templates_key, who["user_key"], part)
            else:
                templates.send_update(db, who["seller_id"], who["user_key"], templates_key, part)
        db.messages.update_one({"_id": row["_id"]}, {"$set": {"pushed_at": now()}})
        pushed += 1
    return pushed

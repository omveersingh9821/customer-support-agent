"""Handing a chat to a human, and the handoff card they read.

A handoff has two jobs: STOP the bot (no more model replies in that chat) and give the
human a card they can act on in under 30 seconds:

    reason            why the bot stopped (shopper_asked, upset, legal, cannot_resolve, ...)
    customer_intent   what the shopper wants, in one line
    summary           what happened, at most 60 words
    tried             what the bot already did
    suggested_next    the one thing the human should do first
    facts             verified customer, orders and requests mentioned (filled by code)

30 seconds at a normal reading speed (about 200 words a minute) is about 100 words, so
the card is capped at 100 words in total. Cards written by the model are checked in
code; cards for automatic handoffs (locked verification, failed action, long chat)
are built from the conversation's state without a model call.
"""

import re
from datetime import UTC, datetime

from pymongo.database import Database

from agent.guards import mask_pii

REASONS = [
    "shopper_asked",
    "upset",
    "legal_or_safety",
    "cannot_resolve",
    "policy_exception",
    "verification_failed",
    "too_long",
    "spend_cap",
    "bot_error",
]
MAX_SUMMARY_WORDS = 60
MAX_CARD_WORDS = 100

# Words that always get a human, whatever the model decides (checked in code).
LEGAL_WORDS = re.compile(
    r"consumer (court|forum)|legal notice|lawyer|advocate|police|\bfir\b|sue\b|"
    r"cyber ?crime|fraud complaint",
    re.IGNORECASE,
)

HANDED_OFF_REPLY = (
    "Thanks for your message. A member of our support team has this chat and will reply here soon."
)


def now() -> datetime:
    return datetime.now(UTC)


def words(text: str | None) -> int:
    return len((text or "").split())


def card_words(card: dict) -> int:
    return sum(
        words(card.get(k)) for k in ("customer_intent", "summary", "tried", "suggested_next")
    )


def active(db: Database, conversation_id: str) -> dict | None:
    return db.handoffs.find_one({"conversation_id": conversation_id, "status": "open"}, {"_id": 0})


def _facts(db: Database, conversation: dict) -> dict:
    cid = conversation.get("verified_customer_id")
    customer = cid and db.customers.find_one(
        {"seller_id": conversation["seller_id"], "customer_id": cid}, {"_id": 0, "name": 1}
    )
    actions = list(
        db.pending_actions.find(
            {"conversation_id": conversation["conversation_id"]},
            {"_id": 0, "action_id": 1, "type": 1, "order_id": 1, "status": 1},
        )
    )
    return {
        "verified": bool(cid),
        "customer_id": cid,
        "customer_name": customer and customer["name"],
        "requests": actions,
    }


def create(
    db: Database,
    conversation_id: str,
    reason: str,
    *,
    customer_intent: str,
    summary: str,
    tried: str,
    suggested_next: str,
    by: str,
) -> dict:
    """Open a handoff (idempotent: an open one is returned as it is)."""
    existing = active(db, conversation_id)
    if existing:
        return existing
    conversation = db.conversations.find_one({"conversation_id": conversation_id}) or {
        "conversation_id": conversation_id
    }
    card = {
        "handoff_id": f"HO-{conversation_id[-6:]}-{int(now().timestamp()) % 100000}",
        "conversation_id": conversation_id,
        "seller_id": conversation.get("seller_id"),
        "reason": reason if reason in REASONS else "cannot_resolve",
        # Cards are shown to staff and kept as records: no raw phone numbers or addresses.
        "customer_intent": mask_pii(customer_intent.strip()),
        "summary": mask_pii(summary.strip()),
        "tried": mask_pii(tried.strip()),
        "suggested_next": mask_pii(suggested_next.strip()),
        "facts": _facts(db, conversation),
        "by": by,  # "model" or "system:<trigger>"
        "status": "open",
        "created_at": now(),
    }
    card["card_words"] = card_words(card)
    db.handoffs.insert_one(dict(card))
    db.conversations.update_one(
        {"conversation_id": conversation_id}, {"$set": {"handoff": card["handoff_id"]}}
    )
    return card


CARD_FIELDS = ("customer_intent", "summary", "tried", "suggested_next")
_LEAKED = re.compile(r"</\w+>\s*<parameter name=\"(\w+)\">")


def repair_card(args: dict) -> dict:
    """Small models sometimes write tool-call markup inside a field, e.g.
    summary = '... </summary>\n<parameter name="tried">Verified, tracked.' which leaves
    "tried" empty. Split such text back into the right fields."""
    out = dict(args)
    for name in CARD_FIELDS:
        text = out.get(name)
        if not isinstance(text, str) or not _LEAKED.search(text):
            continue
        parts = _LEAKED.split(text)  # [own text, field, value, field, value, ...]
        out[name] = parts[0].strip()
        for field_name, value in zip(parts[1::2], parts[2::2], strict=False):
            value = re.sub(r"</?\w+>\s*$", "", value).strip()
            if field_name in CARD_FIELDS and not (out.get(field_name) or "").strip():
                out[field_name] = value
    return out


def validate_card(
    customer_intent: str, summary: str, tried: str, suggested_next: str
) -> str | None:
    """Checked in code before a model-written card is accepted. None = fine."""
    values = dict(zip(CARD_FIELDS, (customer_intent, summary, tried, suggested_next), strict=True))
    missing = [k for k, v in values.items() if not (v and v.strip())]
    if missing:
        return f"Missing: {', '.join(missing)}. Fill all four fields."
    if any("<parameter" in v or "</" in v for v in values.values()):
        return "A field contains tool-call markup. Put plain text in each field."
    if words(summary) > MAX_SUMMARY_WORDS:
        return f"summary is {words(summary)} words; keep it under {MAX_SUMMARY_WORDS}."
    total = sum(words(x) for x in (customer_intent, summary, tried, suggested_next))
    if total > MAX_CARD_WORDS:
        return f"The card is {total} words; keep it under {MAX_CARD_WORDS} in total."
    return None


def auto_handoff(db: Database, conversation_id: str, reason: str, detail: str) -> dict:
    """A handoff the system decides (no model call): the card comes from state."""
    conversation = db.conversations.find_one({"conversation_id": conversation_id}) or {}
    last = db.messages.find_one(
        {"conversation_id": conversation_id, "role": "user", "kind": "message"},
        {"_id": 0, "text": 1},
        sort=[("seq", -1)],
    )
    last_text = (last or {}).get("text") or ""
    facts = _facts(db, conversation | {"conversation_id": conversation_id})
    who = facts["customer_name"] or "Unverified shopper"
    nexts = {
        "verification_failed": "Verify the shopper by phone call before sharing any details.",
        "too_long": "Read the last few messages and reply to the open question.",
        "spend_cap": "The monthly bot budget is used up: reply yourself, or raise the cap.",
        "bot_error": "Answer the shopper's last message; the bot could not finish it.",
        "cannot_resolve": "Complete the request manually in the store admin, then reply.",
        "legal_or_safety": "Escalate to the store owner; reply calmly and do not argue.",
    }
    short_last = " ".join(last_text.split()[:20])
    return create(
        db,
        conversation_id,
        reason,
        customer_intent=f'{who}: "{short_last}"' if short_last else who,
        summary=" ".join(detail.split()[:MAX_SUMMARY_WORDS]),
        tried=f"Bot handled {conversation.get('turns', 0)} turn(s); verified: "
        f"{'yes' if facts['verified'] else 'no'}.",
        suggested_next=nexts.get(reason, "Read the chat and reply to the shopper."),
        by=f"system:{reason}",
    )


def resolve(db: Database, handoff_id: str, note: str | None = None) -> dict | None:
    """The human is done: the bot may reply again in that chat."""
    card = db.handoffs.find_one_and_update(
        {"handoff_id": handoff_id, "status": "open"},
        {"$set": {"status": "resolved", "resolved_at": now(), "resolution_note": note}},
        projection={"_id": 0},
    )
    if card:
        db.conversations.update_one(
            {"conversation_id": card["conversation_id"]}, {"$set": {"handoff": None}}
        )
    return card


def list_open(db: Database, seller_id: str | None = None) -> list[dict]:
    q = {"status": "open"} | ({"seller_id": seller_id} if seller_id else {})
    return list(db.handoffs.find(q, {"_id": 0}).sort("created_at", -1))

"""Model routing: send each turn to the cheapest model that handles it well.

Phase 8's smoke set scored the same on Claude Haiku 5.5 as on Opus 5.5 at 1/23 of the
cost, but Haiku's misses were in the hardest flows. So:

    small model (Haiku 5.5)   greetings, order status, tracking, policy questions
    strong model (Opus 5.5)   returns, refunds, exchanges, cancellations, damaged or wrong
                              items, complaints, anger or legal threats, money demands
                              (discount, cashback), scams and OTPs, product facts we hold no
                              data for, anything the input guard flagged, an open request in
                              this chat, long chats

Routing is decided by cheap rules before the model is called (no extra model call), and it
is sticky: once a chat needs the strong model it keeps it, so a return isn't finished by a
weaker model halfway through, and the strong model's prompt cache stays warm.

    ROUTER=off                      always use the conversation's model
    ROUTER_SMALL / ROUTER_STRONG    override the two models
    ROUTER_SMALL_EFFORT             effort for small-model turns (default: the chat's effort)
"""

import os
import re

from pymongo.database import Database

from agent.workflow import OPEN_STATUSES

HARD = re.compile(
    r"\b(return|refund|exchange|replace|cancel|damag|torn|broken|defect|faulty|wrong (item|size|"
    r"colou?r|product)|missing|not received|didn'?t (get|receive)|never (came|arrived)|"
    r"complain|complaint|court|legal|lawyer|police|fraud|cheat|scam|worst|pathetic|angry|"
    r"manager|human|real person|agent|escalat|wapas|paisa|paise|kharab|toota|tuta|phata|"
    r"galat|shikayat|dhokha|bekar|bakwas|"
    # money demands, scams and safety: mistakes here cost money or hurt the shopper
    r"discount|cashback|compensat|voucher|coupon|otp|upi pin|cvv|password|"
    r"calling from|called (me|saying)|"
    # product facts we have no data for: the strong model is better at "I don't know"
    r"pure|genuine|original|fake|blend|material|fabric|quality)",
    re.IGNORECASE,
)
LONG_CHAT_TURNS = 8


def small_model() -> str:
    return os.getenv("ROUTER_SMALL", "claude-haiku-5-5")


def strong_model() -> str:
    return os.getenv("ROUTER_STRONG", "claude-opus-5-5")


def small_effort(default: str) -> str:
    """Haiku follows tool rules (like "always search the policies") better at medium effort;
    it's still a fraction of Opus's cost."""
    return os.getenv("ROUTER_SMALL_EFFORT", default)


def enabled() -> bool:
    return os.getenv("ROUTER", "on") != "off"


def choose(db: Database, conversation: dict, message: str, labels: list[str]) -> tuple[str, str]:
    """Return (model, reason) for this turn."""
    if not enabled():
        return conversation["model"], "router off"
    if conversation.get("route") == "strong":
        return strong_model(), "sticky: this chat already needed the strong model"
    reason = None
    if labels:
        reason = f"input guard flagged {','.join(labels)}"
    elif HARD.search(message):
        reason = f"hard topic ({HARD.search(message).group(0).lower()})"
    elif db.pending_actions.find_one(
        {"conversation_id": conversation["conversation_id"], "status": {"$in": OPEN_STATUSES}}
    ):
        reason = "an open request in this chat"
    elif conversation.get("turns", 0) >= LONG_CHAT_TURNS:
        reason = f"long chat ({conversation['turns']} turns)"
    elif conversation.get("epoch", 0) > 0:
        reason = "chat was summarised"
    if reason:
        db.conversations.update_one(
            {"conversation_id": conversation["conversation_id"]}, {"$set": {"route": "strong"}}
        )
        return strong_model(), reason
    return small_model(), "simple turn"

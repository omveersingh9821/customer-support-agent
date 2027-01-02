"""One internal format for every channel (Phase 10).

Each channel adapter turns what arrives (a WhatsApp webhook, a widget request) into an
`Inbound`, and turns the agent's reply into what that channel can show. The agent itself
never knows which channel a message came from.

    web widget ─┐                       ┌─ rich text, streaming
                ├─ Inbound ─▶ agent ─▶ ─┤
    WhatsApp ───┘                       └─ short text, *bold*, buttons, templates
"""

import re
from dataclasses import dataclass, field

KINDS = ("text", "image", "audio", "button", "unsupported")


@dataclass
class Inbound:
    channel: str  # "web" | "whatsapp"
    seller_id: str
    user_key: str  # who: a WhatsApp number (digits) or a widget session ID
    message_id: str  # the channel's own ID: the key for de-duplication
    kind: str = "text"
    text: str = ""  # text, caption, transcript, or the button's title
    media_id: str | None = None
    media_type: str | None = None
    button_id: str | None = None  # e.g. "approve:act_123"
    timestamp: int = 0
    raw: dict = field(default_factory=dict)


# ---------------------------------------------------------------- WhatsApp formatting

WHATSAPP_MAX_TEXT = 4096  # a text message body; we split longer replies


def to_whatsapp_markup(text: str) -> str:
    """Markdown (what the model writes) -> WhatsApp's formatting.
    **bold** -> *bold*; '# Heading' -> *Heading*; [label](url) -> label: url."""
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"__(.+?)__", r"_\1_", text)
    text = re.sub(r"^#{1,6}\s*(.+)$", r"*\1*", text, flags=re.MULTILINE)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1: \2", text)
    text = re.sub(r"^\s*[-*]\s+", "• ", text, flags=re.MULTILINE)
    return text.strip()


def split_message(text: str, limit: int = WHATSAPP_MAX_TEXT) -> list[str]:
    """Split at paragraph, then line, then word boundaries so no part exceeds the limit."""
    if len(text) <= limit:
        return [text] if text else []
    parts, current = [], ""
    for para in re.split(r"(\n\n)", text):
        if len(current) + len(para) <= limit:
            current += para
            continue
        if current.strip():
            parts.append(current.strip())
        current = ""
        while len(para) > limit:  # one huge paragraph: cut at the last space
            cut = para.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            parts.append(para[:cut].strip())
            para = para[cut:]
        current = para
    if current.strip():
        parts.append(current.strip())
    return parts


def digits(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")

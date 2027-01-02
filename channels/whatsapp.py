"""WhatsApp Cloud API adapter (Phase 10).

Formats follow Meta's docs (Graph API v27.0, checked Jan 2027):
    webhook verify   GET  ?hub.mode=subscribe&hub.verify_token=...&hub.challenge=...
    signature        X-Hub-Signature-256: sha256=<HMAC-SHA256(app secret, raw body)>
    inbound          entry[].changes[].value.{metadata.phone_number_id, contacts[], messages[],
                     statuses[]}; message types text / image / audio / interactive / button
    send             POST /{version}/{phone_number_id}/messages
    media            GET /{version}/{media_id} -> {url}; GET url with the same bearer token
    buttons          at most 3, title <= 20 chars, body <= 1024 chars
    outside 24 hours only templates may be sent (error 131047 otherwise)
Meta retries a webhook for up to 36 hours until it gets a 200, so the same message can
arrive more than once: de-duplicate on the message ID.

Without WHATSAPP_TOKEN the client runs in fake mode: nothing leaves this machine, every
"sent" message is written to the wa_outbox collection (the console's WhatsApp simulator
shows it). With a token the same calls go to graph.facebook.com.
"""

import hashlib
import hmac
import json
import logging
import os

import httpx
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from channels import sessions
from channels.base import Inbound, digits
from store.chats import now

log = logging.getLogger(__name__)

API_BASE = "https://graph.facebook.com/v27.0"
FAKE_SECRET = "fake-app-secret"  # used only in fake mode, so the simulator can sign
MAX_BUTTONS, MAX_BUTTON_TITLE, MAX_BODY = 3, 20, 1024


def app_secret() -> str:
    return os.getenv("WHATSAPP_APP_SECRET") or FAKE_SECRET


def verify_token() -> str:
    return os.getenv("WHATSAPP_VERIFY_TOKEN", "local-verify-token")


def fake_mode() -> bool:
    return not os.getenv("WHATSAPP_TOKEN")


# ---------------------------------------------------------------- inbound


def sign(body: bytes, secret: str | None = None) -> str:
    return "sha256=" + hmac.new((secret or app_secret()).encode(), body, hashlib.sha256).hexdigest()


def signature_ok(body: bytes, header: str | None) -> bool:
    """Constant-time compare, so the check itself leaks nothing about the secret."""
    return bool(header) and hmac.compare_digest(sign(body), header.strip())


def ensure_schema(db: Database) -> None:
    db.wa_inbound.create_index("message_id", unique=True)  # the de-duplication key
    db.wa_inbound.create_index([("status", 1), ("received_at", 1)])
    db.wa_outbox.create_index("key", unique=True)  # one send per reply part
    sessions.ensure_schema(db)


def seller_for_number(db: Database, phone_number_id: str) -> str | None:
    seller = db.sellers.find_one({"whatsapp.phone_number_id": phone_number_id}, {"seller_id": 1})
    return seller["seller_id"] if seller else None


def parse(db: Database, payload: dict) -> list[Inbound]:
    """Webhook JSON -> Inbound messages. Status updates (sent/delivered/read) are skipped."""
    out = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            seller_id = seller_for_number(db, value.get("metadata", {}).get("phone_number_id"))
            if seller_id is None:
                continue
            for m in value.get("messages", []):
                kind, text, media, button = "unsupported", "", None, None
                t = m.get("type")
                if t == "text":
                    kind, text = "text", m.get("text", {}).get("body", "")
                elif t == "image":
                    kind, media = "image", m.get("image", {})
                    text = media.get("caption", "")
                elif t == "audio":
                    kind, media = "audio", m.get("audio", {})
                elif t == "interactive":
                    reply = m.get("interactive", {})
                    reply = reply.get("button_reply") or reply.get("list_reply") or {}
                    kind, button, text = "button", reply.get("id"), reply.get("title", "")
                elif t == "button":  # a quick-reply button on a template
                    b = m.get("button", {})
                    kind, button, text = "button", b.get("payload"), b.get("text", "")
                out.append(
                    Inbound(
                        channel="whatsapp",
                        seller_id=seller_id,
                        user_key=digits(m.get("from") or m.get("from_user_id") or ""),
                        message_id=m["id"],
                        kind=kind,
                        text=text,
                        media_id=(media or {}).get("id"),
                        media_type=(media or {}).get("mime_type"),
                        button_id=button,
                        timestamp=int(m.get("timestamp") or 0),
                        raw=m,
                    )
                )
    return out


def handle_webhook(db: Database, body: bytes, signature: str | None) -> dict:
    """Check, de-duplicate, queue. Fast: no model call here, so Meta gets its 200 at once."""
    if not signature_ok(body, signature):
        return {"ok": False, "error": "bad_signature"}
    ensure_schema(db)
    queued, duplicates = 0, 0
    for msg in parse(db, json.loads(body)):
        doc = {
            "message_id": msg.message_id,
            "seller_id": msg.seller_id,
            "user_key": msg.user_key,
            "kind": msg.kind,
            "text": msg.text,
            "media_id": msg.media_id,
            "media_type": msg.media_type,
            "button_id": msg.button_id,
            "timestamp": msg.timestamp,
            "status": "queued",
            "attempts": 0,
            "received_at": now(),
        }
        try:
            db.wa_inbound.insert_one(doc)  # the unique index makes this the dedupe
            queued += 1
        except DuplicateKeyError:
            duplicates += 1
    return {"ok": True, "queued": queued, "duplicates": duplicates}


# ---------------------------------------------------------------- outbound


class WhatsAppClient:
    def __init__(self, db: Database, seller_id: str):
        self.db, self.seller_id = db, seller_id
        seller = db.sellers.find_one({"seller_id": seller_id}, {"whatsapp": 1}) or {}
        self.phone_number_id = (seller.get("whatsapp") or {}).get("phone_number_id", "")

    def _send(self, key: str, to: str, body: dict) -> dict | None:
        """Send once per key. A retried job finds the key and doesn't send again."""
        record = {
            "key": key,
            "seller_id": self.seller_id,
            "to": to,
            "type": body["type"],
            "body": body,
            "status": "sending",
            "created_at": now(),
        }
        try:
            self.db.wa_outbox.insert_one(record)
        except DuplicateKeyError:
            return None  # already sent (or being sent) for this key
        if fake_mode():
            self.db.wa_outbox.update_one({"key": key}, {"$set": {"status": "sent"}})
            return {"messages": [{"id": "wamid.fake." + hashlib.sha1(key.encode()).hexdigest()}]}
        try:
            r = httpx.post(
                f"{os.getenv('WHATSAPP_API_BASE', API_BASE)}/{self.phone_number_id}/messages",
                headers={"Authorization": f"Bearer {os.environ['WHATSAPP_TOKEN']}"},
                json={
                    "messaging_product": "whatsapp",
                    "recipient_type": "individual",
                    **body,
                    "to": to,
                },
                timeout=20,
            )
            data = r.json()
            r.raise_for_status()
        except (httpx.HTTPError, ValueError) as e:
            error = (locals().get("data") or {}).get("error", {})
            self.db.wa_outbox.update_one(
                {"key": key},
                {"$set": {"status": "failed", "error": error or str(e)[:200]}},
            )
            raise SendError(error.get("code"), error.get("message") or str(e)) from e
        self.db.wa_outbox.update_one(
            {"key": key}, {"$set": {"status": "sent", "wamid": data["messages"][0]["id"]}}
        )
        return data

    def text(self, key: str, to: str, text: str):
        return self._send(key, to, {"type": "text", "text": {"body": text}})

    def buttons(self, key: str, to: str, body: str, buttons: list[tuple[str, str]]):
        """buttons: [(id, title)], at most 3, titles up to 20 characters."""
        assert len(buttons) <= MAX_BUTTONS
        return self._send(
            key,
            to,
            {
                "type": "interactive",
                "interactive": {
                    "type": "button",
                    "body": {"text": body[:MAX_BODY]},
                    "action": {
                        "buttons": [
                            {"type": "reply", "reply": {"id": i, "title": t[:MAX_BUTTON_TITLE]}}
                            for i, t in buttons
                        ]
                    },
                },
            },
        )

    def template(self, key: str, to: str, name: str, params: list[str], buttons=None, lang="en"):
        components = [
            {"type": "body", "parameters": [{"type": "text", "text": _param(p)} for p in params]}
        ]
        for index, payload in enumerate(buttons or []):
            components.append(
                {
                    "type": "button",
                    "sub_type": "quick_reply",
                    "index": str(index),
                    "parameters": [{"type": "payload", "payload": payload}],
                }
            )
        return self._send(
            key,
            to,
            {
                "type": "template",
                "template": {"name": name, "language": {"code": lang}, "components": components},
            },
        )

    def media(self, media_id: str) -> tuple[bytes, str]:
        """Download an inbound image or voice note. Fake mode: from the wa_media collection."""
        if fake_mode():
            doc = self.db.wa_media.find_one({"media_id": media_id})
            if doc is None:
                raise SendError(None, f"no media {media_id}")
            return bytes(doc["data"]), doc["mime_type"]
        headers = {"Authorization": f"Bearer {os.environ['WHATSAPP_TOKEN']}"}
        base = os.getenv("WHATSAPP_API_BASE", API_BASE)
        meta = httpx.get(f"{base}/{media_id}", headers=headers, timeout=20).json()
        r = httpx.get(meta["url"], headers=headers, timeout=60)  # the URL lives 5 minutes
        r.raise_for_status()
        return r.content, meta.get("mime_type", "application/octet-stream")


class SendError(Exception):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code


OUTSIDE_WINDOW = 131047  # "More than 24 hours have passed since the recipient last replied"


def _param(text: str) -> str:
    """Template parameters can't hold new lines or long runs of spaces."""
    return " ".join(str(text).split())[:1000]


def outbox(db: Database, to: str | None = None, since=None) -> list[dict]:
    q = {}
    if to:
        q["to"] = digits(to)
    if since is not None:
        q["created_at"] = {"$gt": since}
    return list(db.wa_outbox.find(q, {"_id": 0}).sort([("created_at", 1), ("key", 1)]))


def shown_text(record: dict) -> str:
    """What the phone would show for an outbox record (for the simulator and evals)."""
    body = record["body"]
    if body["type"] == "text":
        return body["text"]["body"]
    if body["type"] == "interactive":
        i = body["interactive"]
        titles = " | ".join(b["reply"]["title"] for b in i["action"]["buttons"])
        return f"{i['body']['text']}\n[{titles}]"
    from channels.templates import TEMPLATES, render

    t = body["template"]
    params = [p["text"] for c in t["components"] if c["type"] == "body" for p in c["parameters"]]
    shown = render(t["name"], params) if t["name"] in TEMPLATES else " · ".join(params)
    buttons = TEMPLATES.get(t["name"], {}).get("buttons")
    return shown + (f"\n[{' | '.join(buttons)}]" if buttons else "")

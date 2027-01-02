"""HTTP routes for Phase 10 channels.

/webhooks/whatsapp             Meta's webhook: GET to verify, POST for messages
/widget/...                    the public web widget (its own app, with CORS)
/api/whatsapp/...              the console's WhatsApp simulator and outbox
/api/sellers/{id}/whatsapp/... proactive template sends
"""

import base64
import json
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field
from pymongo.database import Database
from pymongo.errors import PyMongoError

from agent import chat, llm
from channels import templates, web, whatsapp, worker
from channels.base import digits
from store import chats

WIDGET_DIR = Path(__file__).resolve().parent.parent / "web" / "widget"

router = APIRouter()


def _db() -> Database:
    """The store, honouring test overrides of app.main.store_db (one helper for both the
    main app and the widget app, without a circular import)."""
    from app.main import app, store_db

    return app.dependency_overrides.get(store_db, store_db)()


# ---------------------------------------------------------------- WhatsApp webhook


@router.get("/webhooks/whatsapp", response_class=PlainTextResponse)
def whatsapp_verify(
    mode: str = Query("", alias="hub.mode"),
    token: str = Query("", alias="hub.verify_token"),
    challenge: str = Query("", alias="hub.challenge"),
) -> str:
    """Meta calls this once when you save the webhook URL in the App Dashboard."""
    if mode == "subscribe" and token == whatsapp.verify_token():
        return challenge
    raise HTTPException(status_code=403, detail="Verification failed")


@router.post("/webhooks/whatsapp")
async def whatsapp_webhook(request: Request) -> dict:
    """Check the signature on the raw bytes, de-duplicate, queue, answer 200 at once."""
    body = await request.body()
    result = whatsapp.handle_webhook(_db(), body, request.headers.get("x-hub-signature-256"))
    if not result["ok"]:
        raise HTTPException(status_code=401, detail="Bad signature")
    return result


# ---------------------------------------------------------------- simulator (console)


class SimMessage(BaseModel):
    seller_id: str = "desi-threads"
    phone: str = Field(..., min_length=10)
    text: str | None = None
    button_id: str | None = None
    button_title: str | None = None
    audio_b64: str | None = None  # a recorded voice note from the browser
    audio_type: str = "audio/webm"
    image_b64: str | None = None
    image_type: str = "image/jpeg"
    repeat: int = Field(1, ge=1, le=3)  # >1 = Meta delivering the same webhook again


def build_payload(db: Database, m: SimMessage) -> dict:
    """A webhook body shaped like Meta's, for the simulator and the evals."""
    seller = db.sellers.find_one({"seller_id": m.seller_id}, {"whatsapp": 1}) or {}
    pnid = (seller.get("whatsapp") or {}).get("phone_number_id", "")
    msg: dict = {
        "from": digits(m.phone),
        "id": f"wamid.sim.{uuid.uuid4().hex}",
        "timestamp": str(int(time.time())),
    }
    if m.button_id:
        msg |= {
            "type": "interactive",
            "interactive": {
                "type": "button_reply",
                "button_reply": {"id": m.button_id, "title": m.button_title or m.button_id},
            },
        }
    elif m.audio_b64 or m.image_b64:
        kind = "audio" if m.audio_b64 else "image"
        media_id = f"media.sim.{uuid.uuid4().hex[:12]}"
        mime = m.audio_type if m.audio_b64 else m.image_type
        from bson import Binary

        db.wa_media.insert_one(
            {"media_id": media_id, "mime_type": mime,
             "data": Binary(base64.b64decode(m.audio_b64 or m.image_b64))}
        )  # fmt: skip
        msg |= {"type": kind, kind: {"id": media_id, "mime_type": mime}}
        if kind == "image" and m.text:
            msg["image"]["caption"] = m.text
        if kind == "audio":
            msg["audio"]["voice"] = True
    else:
        msg |= {"type": "text", "text": {"body": m.text or ""}}
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA-SIM",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "", "phone_number_id": pnid},
                            "contacts": [{"profile": {"name": "Sim"}, "wa_id": digits(m.phone)}],
                            "messages": [msg],
                        },
                    }
                ],
            }
        ],
    }


@router.post("/api/whatsapp/simulate")
def whatsapp_simulate(body: SimMessage) -> dict:
    """Pretend to be a phone: build Meta's webhook, sign it, deliver it (maybe twice)."""
    if not whatsapp.fake_mode():
        raise HTTPException(status_code=400, detail="The simulator only runs in fake mode")
    db = _db()
    raw = json.dumps(build_payload(db, body)).encode()
    results = [whatsapp.handle_webhook(db, raw, whatsapp.sign(raw)) for _ in range(body.repeat)]
    return {"deliveries": results}


@router.post("/api/whatsapp/process")
def whatsapp_process() -> dict:
    """Run the worker once now (it also runs in the background with the server)."""
    db = _db()
    try:
        return {"processed": worker.process_pending(db)}
    except (chat.ChatError, llm.LLMError, PyMongoError) as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/api/whatsapp/outbox")
def whatsapp_outbox(phone: str | None = None) -> dict:
    db = _db()
    items = whatsapp.outbox(db, phone)
    for i in items:
        i["shown"] = whatsapp.shown_text(i)
    inbound = list(
        db.wa_inbound.find(
            {"user_key": digits(phone)} if phone else {},
            {"_id": 0, "message_id": 1, "user_key": 1, "kind": 1, "text": 1, "transcript": 1,
             "button_id": 1, "status": 1, "received_at": 1, "merged_into": 1},
        ).sort("received_at", 1)
    )  # fmt: skip
    return {"outbox": items, "inbound": inbound, "fake_mode": whatsapp.fake_mode()}


@router.post("/api/sellers/{seller_id}/whatsapp/proactive")
def whatsapp_proactive(seller_id: str, kind: str = Query(..., pattern="^(ofd|cod)$")) -> dict:
    db = _db()
    whatsapp.ensure_schema(db)
    sent = (
        templates.out_for_delivery(db, seller_id)
        if kind == "ofd"
        else templates.cod_confirmations(db, seller_id)
    )
    return {"sent": sent}


# ---------------------------------------------------------------- the widget app

widget_app = FastAPI(title="Support widget", docs_url=None, redoc_url=None, openapi_url=None)
widget_app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # any shop's site; a seller can restrict it (sellers.widget)
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


class WidgetMessage(BaseModel):
    session: str
    message: str = Field(..., min_length=1, max_length=2000)


def _sse(event: dict) -> str:
    return f"event: {event['type']}\ndata: {json.dumps(event, default=str)}\n\n"


@widget_app.get("/widget.js", include_in_schema=False)
def widget_js() -> FileResponse:
    return FileResponse(WIDGET_DIR / "widget.js", media_type="application/javascript")


@widget_app.get("/demo", include_in_schema=False)
def widget_demo() -> FileResponse:
    return FileResponse(WIDGET_DIR / "demo.html")


@widget_app.post("/{seller_id}/chat")
def widget_chat(seller_id: str, body: WidgetMessage, request: Request) -> StreamingResponse:
    db = _db()
    try:
        web.check(db, seller_id, body.session, request.headers.get("origin"))
        events = web.events(db, seller_id, body.session, body.message)
        first = next(events)
    except web.WidgetError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    except (chat.ChatError, llm.LLMError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    def stream() -> Iterator[str]:
        yield _sse(first)
        try:
            for event in events:
                yield _sse(event)
        except (chat.ChatError, llm.LLMError, PyMongoError):
            yield _sse(
                {"type": "error", "detail": "Sorry, something went wrong. Please try again."}
            )

    return StreamingResponse(
        stream(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )  # fmt: skip


@widget_app.get("/{seller_id}/history")
def widget_history(seller_id: str, session: str, request: Request) -> dict:
    db = _db()
    try:
        web.check(db, seller_id, session, request.headers.get("origin"))
    except web.WidgetError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    return web.history(db, seller_id, session)


@widget_app.post("/{seller_id}/photos")
async def widget_photo(seller_id: str, session: str, request: Request, file: UploadFile) -> dict:
    db = _db()
    try:
        web.check(db, seller_id, session, request.headers.get("origin"))
    except web.WidgetError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    from channels import sessions

    conversation_id = sessions.conversation_for(db, seller_id, "web", session)
    try:
        count = chats.save_photo(db, conversation_id, file.filename, file.content_type,
                                 await file.read())  # fmt: skip
    except (ValueError, LookupError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"ok": True, "photos": count}

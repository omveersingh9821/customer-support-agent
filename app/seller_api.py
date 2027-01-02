"""Seller portal API (Phase 11): onboarding and the seller's own data.

Auth: `Authorization: Bearer sk_seller_…` (from sign-up). The key becomes a TenantDB, and
the routes below only ever see that: there is no seller_id parameter to tamper with, and
an ID belonging to another seller is simply "not found" (404), never "forbidden" (which
would confirm it exists).

    POST /api/portal/signup                 -> {seller_id, key}   (no auth; key shown once)
    GET  /api/portal/me                     -> seller + go-live checklist
    POST /api/portal/policies               -> upload a policy file
    POST /api/portal/store                  -> {platform: demo|shopify, ...}
    POST /api/portal/whatsapp               -> {phone_number_id, display_phone, approvers}
    PUT  /api/portal/settings               -> tone, languages, hours, rules, cap
    POST /api/portal/tests/generate | run   -> auto-generated test questions
    POST /api/portal/chat                   -> preview chat (works in sandbox)
    POST /api/portal/go-live
    GET  /api/portal/conversations | actions | usage | alerts
    POST /api/portal/actions/{id}/decide
"""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, File, Header, HTTPException, UploadFile
from pydantic import BaseModel, Field
from pymongo.database import Database

from onboarding import service, testgen
from store.tenant import TenantDB

router = APIRouter(prefix="/api/portal", tags=["seller portal"])


def _db() -> Database:
    from app.main import app, store_db

    return app.dependency_overrides.get(store_db, store_db)()


def tenant(authorization: Annotated[str | None, Header()] = None) -> TenantDB:
    key = (authorization or "").removeprefix("Bearer ").strip()
    t = service.tenant_for_key(_db(), key)
    if t is None:
        raise HTTPException(status_code=401, detail="Missing or unknown seller key")
    return t


Tenant = Annotated[TenantDB, Depends(tenant)]


def _fail(e: Exception):
    status = getattr(e, "status", 400)
    raise HTTPException(status_code=status, detail=str(e)) from e


class Signup(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    tone: str = Field(default="warm, polite, concise", max_length=80)
    languages: list[str] = Field(default_factory=lambda: ["en", "hi"])


@router.post("/signup")
def signup(body: Signup) -> dict:
    try:
        return service.signup(_db(), body.name, body.tone, body.languages)
    except service.OnboardingError as e:
        _fail(e)


@router.get("/me")
def me(t: Tenant) -> dict:
    seller = t.seller()
    store = dict(seller.get("store") or {})
    store.pop("token_enc", None)  # never leaves the server
    return {
        "seller": {
            k: seller.get(k)
            for k in (
                "seller_id",
                "name",
                "support_tone",
                "languages",
                "status",
                "business_hours",
                "escalation_email",
                "approval_rules",
                "limits",
                "whatsapp",
            )
        }
        | {"store": store or None},
        "checklist": service.checklist(t),
    }


@router.post("/policies")
async def upload_policy(t: Tenant, file: Annotated[UploadFile, File()]) -> dict:
    from rag import store as rag_store

    data = await file.read()
    if len(data) > 5_000_000:
        raise HTTPException(status_code=413, detail="Policy files must be under 5 MB")
    try:
        doc = await asyncio.to_thread(
            rag_store.ingest, t.raw, t.seller_id, file.filename or "policy.txt", data
        )
    except ValueError as e:
        _fail(e)
    service.mark(t, "policies")
    return doc


class StoreBody(BaseModel):
    platform: str
    shop_domain: str = ""
    token: str = ""
    base_url: str | None = None


@router.post("/store")
def connect_store(t: Tenant, body: StoreBody) -> dict:
    try:
        return service.connect_store(t, body.platform, body.shop_domain, body.token, body.base_url)
    except service.OnboardingError as e:
        _fail(e)


class WhatsAppBody(BaseModel):
    phone_number_id: str
    display_phone: str = ""
    approvers: list[str]


@router.post("/whatsapp")
def connect_whatsapp(t: Tenant, body: WhatsAppBody) -> dict:
    try:
        return service.connect_whatsapp(t, body.phone_number_id, body.display_phone, body.approvers)
    except service.OnboardingError as e:
        _fail(e)


@router.put("/settings")
def settings(t: Tenant, body: dict) -> dict:
    try:
        return service.save_settings(t, body)
    except (service.OnboardingError, ValueError) as e:
        _fail(e)


class TestOrders(BaseModel):
    orders: list[dict] = Field(default_factory=list, max_length=6)  # [{order_id, phone}]


@router.post("/tests/generate")
def generate_tests(t: Tenant, body: TestOrders | None = None) -> dict:
    return testgen.generate(t, (body.orders if body else None) or None)


@router.post("/tests/run")
def run_tests(t: Tenant) -> dict:
    try:
        return testgen.run(t)
    except LookupError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


@router.get("/tests/latest")
def latest_tests(t: Tenant) -> dict:
    s = t.onboarding_tests.find_one({"kind": "set"}, {"_id": 0}, sort=[("created_at", -1)])
    r = t.onboarding_tests.find_one({"kind": "run"}, {"_id": 0}, sort=[("created_at", -1)])
    return {"set": s, "run": r}


class PreviewChat(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = None


@router.post("/chat")
def preview_chat(t: Tenant, body: PreviewChat) -> dict:
    """The seller tries the bot as a shopper would (works before go-live)."""
    from agent import chat

    try:
        r = chat.run_turn(t.raw, body.message, body.conversation_id, t.seller_id)
    except chat.ChatError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    t.conversations.update_one(
        {"conversation_id": r["conversation_id"]}, {"$set": {"channel": "sandbox"}}
    )
    out = {k: r.get(k) for k in ("conversation_id", "reply", "handoff", "with_human")}
    return out | {"cost_inr": round(r.get("cost_inr") or 0.0, 2)}


@router.post("/go-live")
def go_live(t: Tenant) -> dict:
    try:
        return service.go_live(t)
    except service.OnboardingError as e:
        _fail(e)


@router.get("/conversations")
def conversations(t: Tenant, limit: int = 50) -> list[dict]:
    rows = t.conversations.find({}, {"_id": 0, "system_prompt": 0}).sort("updated_at", -1)
    return list(rows.limit(min(limit, 200)))


@router.get("/conversations/{conversation_id}")
def conversation(t: Tenant, conversation_id: str) -> dict:
    c = t.conversations.find_one({"conversation_id": conversation_id}, {"_id": 0})
    if not c:
        raise HTTPException(status_code=404, detail="Conversation not found")
    rows = t.messages.find({"conversation_id": conversation_id}, {"_id": 0, "content": 0}).sort(
        "seq", 1
    )
    return {"conversation": c, "messages": list(rows)}


@router.get("/actions")
def actions(t: Tenant, status: str | None = None) -> list[dict]:
    q = {"status": status} if status else {}
    return list(t.pending_actions.find(q, {"_id": 0}).sort("created_at", -1).limit(100))


class Decision(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=300)


@router.post("/actions/{action_id}/decide")
def decide(t: Tenant, action_id: str, body: Decision) -> dict:
    from agent import workflow

    if not t.pending_actions.find_one({"action_id": action_id}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Request not found")
    try:
        return workflow.decide_action(
            t.raw, action_id, body.approve, by="seller:portal", note=body.note
        )
    except (workflow.DecisionError, ValueError, LookupError) as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


@router.get("/usage")
def usage(t: Tenant) -> dict:
    from agent import metering

    return metering.usage(t.raw, t.seller_id)


@router.get("/alerts")
def alerts(t: Tenant) -> list[dict]:
    return list(t.alerts.find({}, {"_id": 0}).sort("created_at", -1).limit(50))

"""FastAPI service: the fake store API plus a local test console.

Run:   uv run uvicorn app.main:app --reload
Open:  http://127.0.0.1:8000/          (test console UI: chat, orders, Ask Claude, tools)
       http://127.0.0.1:8000/docs      (interactive API docs)

No Atlas yet?  STORE_BACKEND=memory uv run uvicorn app.main:app --reload
"""

import json
import os
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlparse

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from pymongo.database import Database
from pymongo.errors import PyMongoError

from agent import chat, llm
from agent.guards import install_log_masking
from rag import store as rag_store
from rag import vectors
from rag.parse import UnsupportedFile
from store import chats, db
from store.seed import TODAY, as_dt, seed

load_dotenv()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Phase 10: the WhatsApp worker runs alongside the server (CHANNEL_WORKER=off to skip,
    e.g. when it runs as its own process: python -m channels.worker)."""
    stop = None
    if os.getenv("CHANNEL_WORKER", "on") != "off":
        from channels import worker

        stop = worker.start_in_background(db.get_db())
    yield
    if stop:
        stop.set()


app = FastAPI(title="Seller Support Agent", version="0.3.0", lifespan=lifespan)


install_log_masking()  # Phase 6: no raw phone numbers or addresses in logs


CONSOLE_HTML = Path(__file__).resolve().parent.parent / "web" / "console" / "index.html"


def store_db() -> Database:
    """The store database, as a dependency: tests swap in an in-memory fake."""
    return db.get_db()


StoreDB = Annotated[Database, Depends(store_db)]


@app.exception_handler(PyMongoError)
def mongo_error(_: Request, exc: PyMongoError) -> JSONResponse:
    # e.g. bad Atlas credentials or a blocked IP: show the reason instead of a 500 stack trace
    return JSONResponse(status_code=503, content={"detail": f"MongoDB error: {exc}"})


@app.exception_handler(RuntimeError)
def config_error(_: Request, exc: RuntimeError) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(exc)})


# ---------------------------------------------------------------- pages


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/console")


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict:
    """Liveness (Phase 11): the process answers. Doesn't touch the database, so a database
    blip doesn't make the platform restart every container at once."""
    return {"ok": True}


@app.get("/readyz", include_in_schema=False)
def readyz(database: StoreDB) -> JSONResponse:
    """Readiness: can this container serve traffic (is the database reachable)?"""
    try:
        if db.is_real_mongo(database):
            db.ping(database)
        return JSONResponse({"ok": True})
    except (PyMongoError, RuntimeError) as e:
        return JSONResponse({"ok": False, "error": type(e).__name__}, status_code=503)


@app.get("/portal", include_in_schema=False)
def portal() -> FileResponse:
    """Phase 11: the seller onboarding wizard (uses /api/portal with the seller's key)."""
    return FileResponse(CONSOLE_HTML.parent.parent / "portal" / "index.html")


@app.get("/console", include_in_schema=False)
def console() -> FileResponse:
    return FileResponse(CONSOLE_HTML)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


# ---------------------------------------------------------------- status


@app.get("/api/status")
def status() -> dict:
    """Is the store reachable, and how is the LLM configured? Never returns secrets."""
    store = {"backend": db.backend(), "database": None, "ok": False, "error": None, "orders": None}
    try:
        database = store_db()
        store["database"] = database.name
        db.ping(database)
        store["orders"] = database.orders.count_documents({})
        store["ok"] = True
    except (PyMongoError, RuntimeError) as e:
        store["error"] = str(e).split(", full error")[0]  # keep the readable part

    base_url = os.getenv("ANTHROPIC_BASE_URL")
    return {
        "store": store,
        "llm": {
            "model": llm.configured_model(),
            "via": urlparse(base_url).netloc if base_url else "api.anthropic.com",
            "gateway": bool(base_url),
            "key_set": bool(os.getenv("ANTHROPIC_API_KEY")),
            "efforts": list(llm.EFFORTS),
            "usd_to_inr": llm.usd_to_inr(),
        },
        "today": TODAY.isoformat(),
    }


@app.get("/api/summary")
def summary(database: StoreDB, seller_id: str = chat.DEFAULT_SELLER) -> dict:
    return db.store_summary(database, as_dt(TODAY), seller_id)


# ---------------------------------------------------------------- store


@app.get("/api/orders")
def list_orders(
    database: StoreDB,
    status: str | None = None,
    payment_mode: str | None = None,
    search: str | None = None,
    seller_id: str = chat.DEFAULT_SELLER,
) -> list[dict]:
    return db.list_orders(
        database, seller_id, status=status, payment_mode=payment_mode, search=search
    )


@app.get("/orders/{order_id}")
@app.get("/api/orders/{order_id}")
def get_order(order_id: str, database: StoreDB, seller_id: str = chat.DEFAULT_SELLER) -> dict:
    order = db.get_order(database, order_id, seller_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"Order {order_id} not found")
    order["returns"] = list(
        database.returns.find({"seller_id": seller_id, "order_id": order["order_id"]}, db.NO_ID)
    )
    return order


@app.get("/api/customers/by-phone")
def customer_by_phone(phone: str, database: StoreDB, seller_id: str = chat.DEFAULT_SELLER) -> dict:
    customer = db.find_customer_by_phone(database, phone, seller_id)
    if customer is None:
        raise HTTPException(status_code=404, detail=f"No customer with phone {phone}")
    customer["orders"] = db.list_orders_for_customer(database, customer["customer_id"], seller_id)
    return customer


@app.get("/api/returns")
def list_returns(database: StoreDB, seller_id: str = chat.DEFAULT_SELLER) -> list[dict]:
    return list(database.returns.find({"seller_id": seller_id}, db.NO_ID).sort("return_id", 1))


@app.post("/api/seed")
def reseed(database: StoreDB) -> dict:
    """Reset the store to the seeded 50 orders. Wipes any changes in this database."""
    seed(database, validators=db.is_real_mongo(database))
    for name in PHASE5_COLLECTIONS:  # requests, approvals and handoffs refer to old orders
        database.drop_collection(name)
    return {"ok": True, "orders": database.orders.count_documents({})}


PHASE5_COLLECTIONS = [
    "pending_actions",
    "store_updates",
    "handoffs",
    "chat_photos",
    "workflow_checkpoints",
    "workflow_checkpoint_writes",
    "customer_profiles",  # Phase 7
    "policy_gaps",
    "faq_suggestions",
    "feedback",  # Phase 8
]


# ---------------------------------------------------------------- connectors (Phase 4)


@app.get("/api/connectors")
def connectors(database: StoreDB, seller_id: str = chat.DEFAULT_SELLER) -> dict:
    """The seller's MCP servers and the tools discovered from them. No secrets: token
    settings are shown as the NAME of the environment variable only."""
    from agent import actions, mcp_host, tools

    seller = database.sellers.find_one({"seller_id": seller_id}, {"store": 1}) or {}
    specs = mcp_host.specs_for(database, seller_id)
    result = {
        "seller_id": seller_id,
        "platform": (seller.get("store") or {"platform": "fake"}).get("platform"),
        "servers": [
            {
                "role": role,
                "transport": spec.get("transport", "inproc"),
                "url": spec.get("url"),
                "token_env": spec.get("token_env"),
            }
            for role, spec in specs.items()
        ],
        "tools": [],
        "error": None,
    }
    try:
        catalog = mcp_host.for_seller(database, seller_id).tools
        result["tools"] = [
            {
                "name": t.name,
                "server": t.conn.role,
                "policy": t.policy,
                # Internal and write tools are never offered to the model (Phase 5).
                "model_sees": None
                if tools._internal(t.policy)
                else list(t.definition["input_schema"]["properties"]),
            }
            for t in catalog.values()
        ] + [
            {
                "name": d["name"],
                "server": "local (RAG)" if d["name"] == "search_policies" else "local (workflow)",
                "policy": {},
                "model_sees": list(d["input_schema"]["properties"]),
            }
            for d in [tools.SEARCH_POLICIES, *actions.DEFINITIONS]
        ]
    except Exception as e:  # noqa: BLE001 - show the problem instead of failing the page
        result["error"] = str(e)[:300]
    return result


# ---------------------------------------------------------------- policies (Phase 3)

MAX_POLICY_BYTES = 5 * 1024 * 1024


@app.get("/api/policies")
def list_policies(database: StoreDB, seller_id: str = chat.DEFAULT_SELLER) -> dict:
    return {
        "documents": rag_store.list_documents(database, seller_id),
        "vector_store": vectors.store_name(database),
        "search_mode": rag_store.default_mode(),
    }


@app.post("/api/policies")
async def upload_policy(
    database: StoreDB, file: UploadFile, seller_id: Annotated[str, Form()] = chat.DEFAULT_SELLER
) -> dict:
    """Upload (or re-upload) a policy: .md, .txt, .pdf or .docx. Same filename = replace."""
    data = await file.read()
    if len(data) > MAX_POLICY_BYTES:
        raise HTTPException(status_code=413, detail="File is larger than 5 MB")
    try:
        rag_store.ensure_policy_indexes(database)
        # ingest blocks for a few seconds on Atlas (waits until searchable): run it off
        # the event loop so other requests keep flowing.
        return await run_in_threadpool(
            rag_store.ingest, database, seller_id, file.filename or "policy.txt", data
        )
    except (UnsupportedFile, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.delete("/api/policies/{doc_id}")
def delete_policy(doc_id: str, database: StoreDB, seller_id: str = chat.DEFAULT_SELLER) -> dict:
    removed = rag_store.delete_document(database, seller_id, doc_id)
    if not removed:
        raise HTTPException(status_code=404, detail=f"No policy {doc_id}")
    return {"ok": True, "removed_chunks": removed}


@app.get("/api/policies/search")
def search_policies(
    database: StoreDB,
    q: str = Query(min_length=2, max_length=300),
    mode: Literal["hybrid", "vector", "keyword"] | None = None,
    k: int = Query(default=5, ge=1, le=20),
    seller_id: str = chat.DEFAULT_SELLER,
) -> dict:
    """What search_policies would return for a question, with scores. For testing RAG."""
    hits = rag_store.search(database, seller_id, q, k=k, mode=mode)
    return {"mode": mode or rag_store.default_mode(), "hits": hits}


# ---------------------------------------------------------------- Claude


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"


@app.post("/api/ask")
def ask_claude(body: AskRequest) -> dict:
    try:
        return llm.ask(body.question, body.effort).to_dict()
    except llm.LLMError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


# ---------------------------------------------------------------- chat (Phase 1)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = None  # omit to start a new conversation
    seller_id: str = chat.DEFAULT_SELLER


def _chat_error(e: Exception) -> HTTPException:
    if isinstance(e, chat.ChatError):
        return HTTPException(status_code=e.status, detail=str(e))
    return HTTPException(status_code=502, detail=str(e))  # llm.LLMError


@app.post("/chat")
def chat_once(body: ChatRequest, database: StoreDB) -> dict:
    """One turn, whole reply at once. Handy for scripts and tests."""
    try:
        return chat.run_turn(database, body.message, body.conversation_id, body.seller_id)
    except (chat.ChatError, llm.LLMError) as e:
        raise _chat_error(e) from e


def _sse(event: dict) -> str:
    # Server-sent events: "event: <name>" and "data: <json>", then a blank line.
    return f"event: {event['type']}\ndata: {json.dumps(event, default=str)}\n\n"


@app.post("/chat/stream")
def chat_stream(body: ChatRequest, database: StoreDB) -> StreamingResponse:
    """One turn, streamed word by word as server-sent events: start, delta..., done."""
    events = chat.stream_reply(database, body.message, body.conversation_id, body.seller_id)
    try:
        # Run up to the first event now, so "conversation not found" is a normal 404,
        # not an error hidden inside a 200 stream.
        first = next(events)
    except (chat.ChatError, llm.LLMError) as e:
        raise _chat_error(e) from e

    def body_stream() -> Iterator[str]:
        yield _sse(first)
        try:
            for event in events:
                yield _sse(event)
        except (chat.ChatError, llm.LLMError, PyMongoError) as e:
            # Headers are already sent, so errors travel as an event the page can show.
            yield _sse({"type": "error", "detail": str(e)})

    return StreamingResponse(
        body_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/conversations")
def list_conversations(database: StoreDB, seller_id: str | None = None) -> list[dict]:
    return chats.list_conversations(database, seller_id)


@app.get("/api/conversations/{conversation_id}")
def get_conversation(conversation_id: str, database: StoreDB) -> dict:
    conversation = chats.get_conversation(database, conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")
    conversation["messages"] = chats.get_messages(database, conversation_id)
    conversation["traces"] = chats.get_traces(database, conversation_id)
    return conversation


# ---------------------------------------------------------------- approvals and handoff (Phase 5)
# The console has no login yet, so anyone who can open it can approve. Phase 11 adds seller
# accounts; the WhatsApp approve/reject buttons come with the WhatsApp channel.


class Decision(BaseModel):
    approved: bool
    note: str | None = Field(default=None, max_length=300)
    by: str = Field(default="seller", max_length=60)


class AgentReply(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class Resolve(BaseModel):
    note: str | None = Field(default=None, max_length=300)


def _action_out(database: Database, action: dict) -> dict:
    from agent import workflow

    action["paused_in_workflow"] = action["status"] == "pending_approval" and workflow.is_paused(
        database, action["action_id"]
    )
    return action


@app.get("/api/actions")
def list_actions(database: StoreDB, status: str | None = None, seller_id: str | None = None):
    query = {k: v for k, v in {"status": status, "seller_id": seller_id}.items() if v}
    rows = database.pending_actions.find(query, db.NO_ID).sort("created_at", -1).limit(100)
    return [_action_out(database, a) for a in rows]


@app.get("/api/actions/{action_id}")
def get_action(action_id: str, database: StoreDB) -> dict:
    action = database.pending_actions.find_one({"action_id": action_id}, db.NO_ID)
    if action is None:
        raise HTTPException(status_code=404, detail=f"No action {action_id}")
    return _action_out(database, action)


@app.post("/api/actions/{action_id}/decide")
def decide(action_id: str, body: Decision, database: StoreDB) -> dict:
    """The seller's click: resumes the paused workflow for this action."""
    from agent import workflow

    try:
        return workflow.decide_action(database, action_id, body.approved, body.by, body.note)
    except workflow.DecisionError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


@app.get("/api/sellers/{seller_id}/rules")
def get_rules(seller_id: str, database: StoreDB) -> dict:
    from agent import returns

    return_rules, approval_rules = returns.seller_rules(database, seller_id)
    return {"return_rules": return_rules, "approval_rules": approval_rules}


@app.put("/api/sellers/{seller_id}/rules")
def set_rules(seller_id: str, body: dict, database: StoreDB) -> dict:
    """Replace the seller's auto-approve rules (a list). [] means: the seller approves all."""
    rules = body.get("approval_rules")
    if not isinstance(rules, list) or any(
        not isinstance(r, dict) or r.get("action") not in ("return", "cancel") for r in rules
    ):
        raise HTTPException(status_code=400, detail="approval_rules: a list of {action, ...}")
    database.sellers.update_one({"seller_id": seller_id}, {"$set": {"approval_rules": rules}})
    return get_rules(seller_id, database)


@app.get("/api/handoffs")
def list_handoffs(database: StoreDB, status: str = "open") -> list[dict]:
    rows = database.handoffs.find({"status": status}, db.NO_ID).sort("created_at", -1)
    return list(rows.limit(100))


@app.post("/api/handoffs/{handoff_id}/reply")
def agent_reply(handoff_id: str, body: AgentReply, database: StoreDB) -> dict:
    card = database.handoffs.find_one({"handoff_id": handoff_id, "status": "open"})
    if card is None:
        raise HTTPException(status_code=404, detail=f"No open handoff {handoff_id}")
    conversation = chats.get_conversation(database, card["conversation_id"])
    chats.append_thread(database, conversation, "agent", body.text)
    return {"ok": True}


@app.post("/api/handoffs/{handoff_id}/resolve")
def resolve_handoff(handoff_id: str, body: Resolve, database: StoreDB) -> dict:
    from agent import handoff

    card = handoff.resolve(database, handoff_id, body.note)
    if card is None:
        raise HTTPException(status_code=404, detail=f"No open handoff {handoff_id}")
    return {"ok": True, "conversation_id": card["conversation_id"]}


# ---------------------------------------------------------------- memory (Phase 7)


@app.post("/api/conversations/{conversation_id}/end")
def end_conversation(conversation_id: str, database: StoreDB) -> dict:
    """What the background job does when a chat goes quiet, on demand: update the profile."""
    from agent import memory

    if not chats.get_conversation(database, conversation_id):
        raise HTTPException(status_code=404, detail=f"No conversation {conversation_id}")
    profile = memory.update_profile(database, conversation_id)
    return {"ok": True, "profile": profile}


@app.post("/api/jobs/profiles")
def profile_job(database: StoreDB, idle_minutes: int = 30) -> dict:
    from agent import memory

    return {"profiled": memory.run_profile_job(database, idle_minutes)}


@app.get("/api/sellers/{seller_id}/customers/{customer_id}/profile")
def customer_profile(seller_id: str, customer_id: str, database: StoreDB) -> dict:
    from agent import memory

    profile = database.customer_profiles.find_one(
        {"seller_id": seller_id, "customer_id": customer_id}, db.NO_ID
    )
    return {"profile": profile, "brief": memory.profile_brief(database, seller_id, customer_id)}


class DeleteData(BaseModel):
    phone: str | None = None  # also finds chats where the shopper never verified


@app.post("/api/sellers/{seller_id}/customers/{customer_id}/delete")
def delete_customer(seller_id: str, customer_id: str, body: DeleteData, database: StoreDB) -> dict:
    """Delete my data: everything this platform holds about one shopper of one seller."""
    from agent import memory

    receipt = memory.delete_customer_data(database, seller_id, customer_id, body.phone)
    return {k: v for k, v in receipt.items() if k != "_id"}


@app.get("/api/sellers/{seller_id}/faq")
def faq_suggestions(seller_id: str, database: StoreDB, status: str = "pending") -> list[dict]:
    rows = database.faq_suggestions.find({"seller_id": seller_id, "status": status}, db.NO_ID)
    return [
        {**r, "examples": [e["text"] for e in r.get("examples", [])]}
        for r in rows.sort("count", -1)
    ]


@app.post("/api/sellers/{seller_id}/insights")
def insights_job(seller_id: str, database: StoreDB) -> dict:
    from agent import memory

    made = memory.run_insights(database, seller_id)
    gaps = database.policy_gaps.count_documents({"seller_id": seller_id, "clustered": False})
    return {"new_suggestions": len(made), "waiting_questions": gaps}


class FaqDecision(BaseModel):
    approve: bool
    answer: str | None = Field(default=None, max_length=2000)


@app.post("/api/faq/{suggestion_id}/decide")
def decide_faq(suggestion_id: str, body: FaqDecision, database: StoreDB) -> dict:
    from agent import memory

    try:
        out = memory.decide_faq(database, suggestion_id, body.answer, body.approve)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if out.get("document"):
        out["document"] = {k: v for k, v in out["document"].items() if k != "_id"}
    return out


# ---------------------------------------------------------------- metrics + feedback (Phase 8)


@app.get("/api/metrics")
def metrics_all(database: StoreDB, days: int = 30) -> dict:
    from agent import metrics

    return {"days": days, "sellers": metrics.seller_metrics(database, days)}


@app.get("/api/metrics/{seller_id}/daily")
def metrics_daily(seller_id: str, database: StoreDB, days: int = 14) -> list[dict]:
    from agent import metrics

    return metrics.daily(database, seller_id, days)


class Feedback(BaseModel):
    rating: Literal["up", "down"]
    comment: str | None = Field(default=None, max_length=500)


@app.post("/api/conversations/{conversation_id}/messages/{seq}/feedback")
def feedback(conversation_id: str, seq: int, body: Feedback, database: StoreDB) -> dict:
    from agent import metrics

    try:
        doc = metrics.record_feedback(database, conversation_id, seq, body.rating, body.comment)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return {k: v for k, v in doc.items() if k != "_id"}


@app.get("/api/feedback")
def feedback_queue(database: StoreDB, seller_id: str | None = None) -> list[dict]:
    from agent import metrics

    return metrics.review_queue(database, seller_id)


class Triage(BaseModel):
    action: Literal["dismiss", "add_to_evals"]


@app.post("/api/feedback/{conversation_id}/{seq}/triage")
def feedback_triage(conversation_id: str, seq: int, body: Triage, database: StoreDB) -> dict:
    from agent import metrics

    try:
        return metrics.triage(database, conversation_id, seq, body.action)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@app.get("/api/chat/{conversation_id}/updates")
def chat_updates(conversation_id: str, database: StoreDB) -> dict:
    """What the shopper's chat window shows besides bot replies: store notifications
    (like a WhatsApp template message), human-agent messages, and handoff state."""
    from agent import handoff

    updates = database.store_updates.find(
        {"conversation_id": conversation_id, "shown_in_reply": {"$ne": True}},
        {"_id": 0, "action_id": 1, "event": 1, "text": 1, "created_at": 1},
    ).sort("created_at", 1)
    thread = database.messages.find(
        {"conversation_id": conversation_id, "kind": "human_thread"},
        {"_id": 0, "seq": 1, "from": 1, "text": 1, "created_at": 1},
    ).sort("seq", 1)
    card = handoff.active(database, conversation_id)
    photos = database.chat_photos.count_documents({"conversation_id": conversation_id})
    return {"updates": list(updates), "thread": list(thread), "handoff": card, "photos": photos}


@app.post("/api/chat/{conversation_id}/photos")
async def attach_photo(conversation_id: str, database: StoreDB, file: UploadFile) -> dict:
    """A shopper's photo (damage proof). Stored with the chat; the return rules count them."""
    data = await file.read()
    try:
        count = chats.save_photo(database, conversation_id, file.filename, file.content_type, data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return {"ok": True, "photos": count}


# Phase 10: channels (WhatsApp webhook, simulator, widget). Imported last: it uses store_db.
from app import channels_api  # noqa: E402

app.include_router(channels_api.router)

from app import seller_api  # noqa: E402 - Phase 11: the seller portal

app.include_router(seller_api.router)
app.mount("/widget", channels_api.widget_app)

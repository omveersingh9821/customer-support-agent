"""FastAPI service: the fake store API plus a local test console.

Run:   uv run uvicorn app.main:app --reload
Open:  http://127.0.0.1:8000/          (test console UI: chat, orders, Ask Claude, tools)
       http://127.0.0.1:8000/docs      (interactive API docs)

No Atlas yet?  STORE_BACKEND=memory uv run uvicorn app.main:app --reload
"""

import json
import os
from collections.abc import Iterator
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
from rag import store as rag_store
from rag import vectors
from rag.parse import UnsupportedFile
from store import chats, db
from store.seed import TODAY, as_dt, seed

load_dotenv()
app = FastAPI(title="Seller Support Agent", version="0.2.0")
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
def summary(database: StoreDB) -> dict:
    return db.store_summary(database, as_dt(TODAY))


# ---------------------------------------------------------------- store


@app.get("/api/orders")
def list_orders(
    database: StoreDB,
    status: str | None = None,
    payment_mode: str | None = None,
    search: str | None = None,
) -> list[dict]:
    return db.list_orders(database, status=status, payment_mode=payment_mode, search=search)


@app.get("/orders/{order_id}")
@app.get("/api/orders/{order_id}")
def get_order(order_id: str, database: StoreDB) -> dict:
    order = db.get_order(database, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"Order {order_id} not found")
    order["returns"] = list(database.returns.find({"order_id": order["order_id"]}, db.NO_ID))
    return order


@app.get("/api/customers/by-phone")
def customer_by_phone(phone: str, database: StoreDB) -> dict:
    customer = db.find_customer_by_phone(database, phone)
    if customer is None:
        raise HTTPException(status_code=404, detail=f"No customer with phone {phone}")
    customer["orders"] = db.list_orders_for_customer(database, customer["customer_id"])
    return customer


@app.get("/api/returns")
def list_returns(database: StoreDB) -> list[dict]:
    return list(database.returns.find({}, db.NO_ID).sort("return_id", 1))


@app.post("/api/seed")
def reseed(database: StoreDB) -> dict:
    """Reset the store to the seeded 50 orders. Wipes any changes in this database."""
    seed(database, validators=db.is_real_mongo(database))
    return {"ok": True, "orders": database.orders.count_documents({})}


# ---------------------------------------------------------------- connectors (Phase 4)


@app.get("/api/connectors")
def connectors(database: StoreDB, seller_id: str = chat.DEFAULT_SELLER) -> dict:
    """The seller's MCP servers and the tools discovered from them. No secrets: token
    settings are shown as the NAME of the environment variable only."""
    from agent import mcp_host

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
                "model_sees": list(t.definition["input_schema"]["properties"]),
            }
            for t in catalog.values()
        ] + [
            {
                "name": "search_policies",
                "server": "local (RAG)",
                "policy": {},
                "model_sees": ["query"],
            }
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

"""FastAPI service: the fake store API plus a local test console.

Run:   uv run uvicorn app.main:app --reload
Open:  http://127.0.0.1:8000/          (test console UI)
       http://127.0.0.1:8000/docs      (interactive API docs)

No Atlas yet?  STORE_BACKEND=memory uv run uvicorn app.main:app --reload
"""

import os
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlparse

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from pymongo.database import Database
from pymongo.errors import PyMongoError

from agent import llm
from store import db
from store.seed import TODAY, as_dt, seed

load_dotenv()
app = FastAPI(title="Seller Support Agent", version="0.1.0")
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

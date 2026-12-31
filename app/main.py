"""FastAPI service. In Phase 0 it only exposes the fake store; Phase 1 adds /chat.

Run:  uv run uvicorn app.main:app --reload
Try:  http://127.0.0.1:8000/orders/ORD-1012  and  http://127.0.0.1:8000/docs
"""

from typing import Annotated

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException
from pymongo.database import Database

from store import db

load_dotenv()
app = FastAPI(title="Seller Support Agent", version="0.1.0")


def store_db() -> Database:
    """The store database, as a dependency: tests swap in an in-memory fake."""
    return db.get_db()


StoreDB = Annotated[Database, Depends(store_db)]


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/orders/{order_id}")
def get_order(order_id: str, database: StoreDB) -> dict:
    order = db.get_order(database, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"Order {order_id} not found")
    return order

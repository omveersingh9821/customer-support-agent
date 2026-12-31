"""FastAPI service. In Phase 0 it only exposes the fake store; Phase 1 adds /chat.

Run:  uv run uvicorn app.main:app --reload
Try:  http://127.0.0.1:8000/orders/ORD-1012  and  http://127.0.0.1:8000/docs
"""

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException

from store import db

load_dotenv()
app = FastAPI(title="Seller Support Agent", version="0.1.0")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/orders/{order_id}")
def get_order(order_id: str) -> dict:
    # One connection per request: SQLite connections must not be shared across threads,
    # and FastAPI runs sync endpoints in a thread pool.
    conn = db.connect()
    try:
        order = db.get_order(conn, order_id)
    finally:
        conn.close()
    if order is None:
        raise HTTPException(status_code=404, detail=f"Order {order_id} not found")
    return order

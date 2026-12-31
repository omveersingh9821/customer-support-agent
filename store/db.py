"""Data access for the fake store.

Functions here return plain dicts, not sqlite rows, so callers (the API now,
agent tools in Phase 2, the MCP server in Phase 4) never depend on SQLite.
"""

import os
import sqlite3
from pathlib import Path

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
DEFAULT_DB_PATH = "store/fake_store.db"


def db_path() -> str:
    return os.getenv("STORE_DB_PATH", DEFAULT_DB_PATH)


def connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_PATH.read_text())


def get_order(conn: sqlite3.Connection, order_id: str) -> dict | None:
    """One order with its customer and shipment joined in, or None if unknown."""
    row = conn.execute(
        """
        SELECT o.*, c.name AS customer_name, c.phone AS customer_phone,
               c.city AS customer_city, c.pincode AS customer_pincode,
               s.awb, s.courier, s.status AS shipment_status,
               s.last_scan_city, s.last_scan_at, s.eta
        FROM orders o
        JOIN customers c ON c.customer_id = o.customer_id
        LEFT JOIN shipments s ON s.order_id = o.order_id
        WHERE o.order_id = ?
        """,
        (order_id.strip().upper(),),  # customers type "ord-1001" too
    ).fetchone()
    return dict(row) if row else None


def list_orders_for_customer(conn: sqlite3.Connection, customer_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM orders WHERE customer_id = ? ORDER BY created_at DESC",
        (customer_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def find_customer_by_phone(conn: sqlite3.Connection, phone: str) -> dict | None:
    digits = "".join(ch for ch in phone if ch.isdigit())[-10:]  # tolerate +91, spaces
    row = conn.execute(
        "SELECT * FROM customers WHERE substr(replace(phone, ' ', ''), -10) = ?",
        (digits,),
    ).fetchone()
    return dict(row) if row else None

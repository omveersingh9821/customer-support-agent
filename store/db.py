"""Data access for the fake store, on MongoDB.

Document model (one database, collections below):

  sellers    {seller_id, name, support_tone, languages}
  customers  {customer_id, seller_id, name, phone, phone_digits, email, city, pincode}
  orders     {order_id, seller_id, customer_id, product_name, category, on_sale, amount_inr,
              payment_mode, status, created_at, delivered_at,
              shipment: {awb, courier, status, last_scan_city, last_scan_at, eta} | null}
  returns    {return_id, seller_id, order_id, reason, status, created_at}

Modelling choices:
- The shipment is EMBEDDED in its order: one shipment per order, always read together,
  so one read answers "where is my order?".
- Returns are a SEPARATE collection: they have their own lifecycle (Phase 5 approvals)
  and an order could have more than one over time.
- `phone_digits` stores the last 10 digits, so phone lookup is an indexed exact match
  instead of string munging at query time.
- Every document carries seller_id: multi-tenancy from day one.

Functions return plain dicts without Mongo's `_id`, so callers (API, agent tools in
Phase 2, the MCP server in Phase 4) never depend on MongoDB types.
"""

import os
from functools import lru_cache

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.database import Database

DEFAULT_DB_NAME = "seller_support"
NO_ID = {"_id": 0}

ORDER_STATUSES = ["placed", "shipped", "out_for_delivery", "delivered", "rto", "cancelled"]
RETURN_STATUSES = [
    "requested",
    "pending_approval",
    "approved",
    "rejected",
    "picked_up",
    "refunded",
]

# MongoDB is schemaless by default; validators make the database itself reject bad writes,
# like CHECK constraints in SQL. (mongomock, used in tests, can't run them.)
VALIDATORS = {
    "orders": {
        "$jsonSchema": {
            "bsonType": "object",
            "required": [
                "order_id",
                "seller_id",
                "customer_id",
                "amount_inr",
                "payment_mode",
                "status",
                "created_at",
            ],
            "properties": {
                "payment_mode": {"enum": ["prepaid", "cod"]},
                "status": {"enum": ORDER_STATUSES},
                "amount_inr": {"bsonType": "int", "minimum": 0},
                "created_at": {"bsonType": "date"},
            },
        }
    },
    "returns": {
        "$jsonSchema": {
            "bsonType": "object",
            "required": ["return_id", "seller_id", "order_id", "status", "created_at"],
            "properties": {"status": {"enum": RETURN_STATUSES}},
        }
    },
}


@lru_cache(maxsize=1)
def get_client() -> MongoClient:
    """One client per process: MongoClient keeps a connection pool, so reuse it."""
    uri = os.getenv("MONGODB_URI")
    if not uri:
        raise RuntimeError("MONGODB_URI is not set; add your Atlas connection string to .env")
    # tz_aware: dates come back as UTC-aware datetimes, avoiding naive/aware mix-ups
    return MongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=5000, appname="seller-support")


def get_db() -> Database:
    return get_client()[os.getenv("MONGODB_DB", DEFAULT_DB_NAME)]


def ensure_schema(db: Database, validators: bool = True) -> None:
    """Create indexes (and validators on a real server). Safe to run repeatedly."""
    if validators:
        existing = set(db.list_collection_names())
        for name, validator in VALIDATORS.items():
            if name in existing:
                db.command("collMod", name, validator=validator)
            else:
                db.create_collection(name, validator=validator)

    db.sellers.create_index("seller_id", unique=True)
    db.customers.create_index("customer_id", unique=True)
    db.customers.create_index([("seller_id", ASCENDING), ("phone_digits", ASCENDING)])
    db.orders.create_index("order_id", unique=True)
    db.orders.create_index([("customer_id", ASCENDING), ("created_at", DESCENDING)])
    db.orders.create_index("shipment.awb", unique=True, sparse=True)
    db.returns.create_index("return_id", unique=True)
    db.returns.create_index("order_id")


def phone_digits(phone: str) -> str:
    """'+91 98001 10137', '09800110137', '98001-10137' -> '9800110137'."""
    return "".join(ch for ch in phone if ch.isdigit())[-10:]


def get_order(db: Database, order_id: str) -> dict | None:
    """One order with its customer attached, or None if unknown."""
    order = db.orders.find_one({"order_id": order_id.strip().upper()}, NO_ID)
    if order is None:
        return None
    order["customer"] = db.customers.find_one(
        {"customer_id": order["customer_id"]},
        {"_id": 0, "name": 1, "phone": 1, "city": 1, "pincode": 1},
    )
    return order


def list_orders_for_customer(db: Database, customer_id: str) -> list[dict]:
    return list(db.orders.find({"customer_id": customer_id}, NO_ID).sort("created_at", -1))


def find_customer_by_phone(db: Database, phone: str) -> dict | None:
    return db.customers.find_one({"phone_digits": phone_digits(phone)}, NO_ID)

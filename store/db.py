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
import re
from datetime import timedelta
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
    "pickup_scheduled",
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


def backend() -> str:
    """'atlas' (default, real MongoDB via MONGODB_URI) or 'memory' (seeded in-memory fake)."""
    return os.getenv("STORE_BACKEND", "atlas").lower()


@lru_cache(maxsize=1)
def _memory_db() -> Database:
    # Local demo mode: an in-memory MongoDB (mongomock, a dev dependency), seeded once.
    # Data resets when the process restarts. Never use this in production.
    import mongomock

    from store.seed import seed

    database = mongomock.MongoClient(tz_aware=True)[DEFAULT_DB_NAME]
    seed(database, validators=False)
    try:  # policies need embeddings (gateway or cache); the demo still works without them
        from rag.ingest import ingest_paths

        ingest_paths(database, "desi-threads", ["data/policies/desi-threads"])
    except Exception as e:  # noqa: BLE001
        print(f"Policies not loaded into the memory store: {e}")
    return database


def get_db() -> Database:
    if backend() == "memory":
        return _memory_db()
    return get_client()[os.getenv("MONGODB_DB", DEFAULT_DB_NAME)]


def is_real_mongo(database: Database) -> bool:
    """True for a real MongoDB server; False for the in-memory fake (mongomock)."""
    return isinstance(database.client, MongoClient)


def ping(database: Database) -> None:
    """Raise if the database can't be reached or rejects our credentials."""
    if is_real_mongo(database):
        database.client.admin.command("ping")


def ensure_schema(db: Database, validators: bool = True) -> None:
    """Create indexes (and validators on a real server). Safe to run repeatedly."""
    if validators:
        existing = set(db.list_collection_names())
        for name, validator in VALIDATORS.items():
            if name in existing:
                db.command("collMod", name, validator=validator)
            else:
                db.create_collection(name, validator=validator)

    # Phase 11: IDs are unique per seller, not globally (two shops can both have ORD-1012),
    # and every index starts with seller_id, so every tenant query can use one.
    for coll, old in (
        ("customers", "customer_id_1"),
        ("orders", "order_id_1"),
        ("returns", "return_id_1"),
        ("returns", "order_id_1"),
        ("orders", "customer_id_1_created_at_-1"),
    ):
        if old in db[coll].index_information():
            db[coll].drop_index(old)  # pre-Phase 11 global index
    db.sellers.create_index("seller_id", unique=True)
    db.customers.create_index([("seller_id", ASCENDING), ("customer_id", ASCENDING)], unique=True)
    db.customers.create_index([("seller_id", ASCENDING), ("phone_digits", ASCENDING)])
    db.orders.create_index([("seller_id", ASCENDING), ("order_id", ASCENDING)], unique=True)
    db.orders.create_index(
        [("seller_id", ASCENDING), ("customer_id", ASCENDING), ("created_at", DESCENDING)]
    )
    db.orders.create_index("shipment.awb", unique=True, sparse=True)  # courier-wide
    db.returns.create_index([("seller_id", ASCENDING), ("return_id", ASCENDING)], unique=True)
    db.returns.create_index([("seller_id", ASCENDING), ("order_id", ASCENDING)])


def phone_digits(phone: str) -> str:
    """'+91 98001 10137', '09800110137', '98001-10137' -> '9800110137'."""
    return "".join(ch for ch in phone if ch.isdigit())[-10:]


def get_order(db: Database, order_id: str, seller_id: str) -> dict | None:
    """One order with its customer attached, or None if unknown."""
    order = db.orders.find_one(
        {"seller_id": seller_id, "order_id": order_id.strip().upper()}, NO_ID
    )
    if order is None:
        return None
    order["customer"] = db.customers.find_one(
        {"seller_id": seller_id, "customer_id": order["customer_id"]},
        {"_id": 0, "name": 1, "phone": 1, "city": 1, "pincode": 1},
    )
    return order


def list_orders_for_customer(db: Database, customer_id: str, seller_id: str) -> list[dict]:
    query = {"seller_id": seller_id, "customer_id": customer_id}
    return list(db.orders.find(query, NO_ID).sort("created_at", -1))


def find_customer_by_phone(db: Database, phone: str, seller_id: str) -> dict | None:
    return db.customers.find_one(
        {"seller_id": seller_id, "phone_digits": phone_digits(phone)}, NO_ID
    )


def list_orders(
    db: Database,
    seller_id: str,
    status: str | None = None,
    payment_mode: str | None = None,
    search: str | None = None,
    limit: int = 100,
) -> list[dict]:
    """Orders for the test console, newest first, with the customer's name attached."""
    query: dict = {"seller_id": seller_id}
    if status:
        query["status"] = status
    if payment_mode:
        query["payment_mode"] = payment_mode
    names = {
        c["customer_id"]: c["name"]
        for c in db.customers.find({"seller_id": seller_id}, {"customer_id": 1, "name": 1})
    }
    if search:
        term = search.strip().lower()
        matching_customers = [cid for cid, name in names.items() if term in name.lower()]
        query["$or"] = [
            {"order_id": {"$regex": re.escape(term), "$options": "i"}},
            {"customer_id": {"$in": matching_customers}},
        ]
    orders = list(db.orders.find(query, NO_ID).sort("created_at", -1).limit(limit))
    for order in orders:
        order["customer_name"] = names.get(order["customer_id"])
    return orders


def store_summary(db: Database, today, seller_id: str) -> dict:
    """Counts of the scenarios the seed builds in, so the console can show them."""
    window_start = today - timedelta(days=7)

    def n(coll: str, **q) -> int:
        return db[coll].count_documents({"seller_id": seller_id, **q})

    return {
        "orders": n("orders"),
        "customers": n("customers"),
        "returns": n("returns"),
        "by_status": {s: n("orders", status=s) for s in ORDER_STATUSES},
        "cod": n("orders", payment_mode="cod"),
        "late_shipments": n(
            "orders", **{"shipment.status": "in_transit", "shipment.eta": {"$lt": today}}
        ),
        "delivered_in_return_window": n("orders", delivered_at={"$gte": window_start}),
    }

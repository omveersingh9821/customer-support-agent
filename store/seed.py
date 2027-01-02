"""Seed the fake store with 50 orders for one seller.

Deterministic: a fixed random seed and a fixed "today", so every run (and every
test, and every eval in later phases) sees exactly the same data.

The data is built to contain the tricky cases a support agent must handle:
delayed shipments, RTO, COD vs prepaid, sale and innerwear items (non-returnable),
deliveries inside and outside the 7-day return window, and customers with
several open orders (so "where is my order?" is ambiguous).

Run:  uv run python -m store.seed      (writes to MONGODB_URI / MONGODB_DB from .env)
"""

import random
from datetime import UTC, date, datetime, timedelta

from dotenv import load_dotenv
from pymongo.database import Database

from store.db import ensure_schema, get_db, phone_digits

TODAY = date(2026, 12, 31)
SELLER_ID = "desi-threads"

# status -> how many orders get it (sums to 50)
STATUS_PLAN = {
    "placed": 6,
    "shipped": 10,
    "out_for_delivery": 6,
    "delivered": 18,
    "rto": 5,
    "cancelled": 5,
}

PRODUCTS = [  # (name, category, price in INR)
    ("Cotton Anarkali Kurta", "apparel", 1499),
    ("Banarasi Silk Saree", "apparel", 4299),
    ("Chikankari Dupatta", "apparel", 899),
    ("Men's Linen Kurta", "apparel", 1299),
    ("Cotton Innerwear Set (3 pcs)", "innerwear", 599),
    ("Oxidised Jhumka Earrings", "jewellery", 449),
    ("Block Print Bedsheet (Double)", "home", 1199),
    ("Kids Lehenga Choli", "apparel", 1799),
]

CUSTOMERS = [  # (name, city, pincode)
    ("Priya Sharma", "Jaipur", "302001"),
    ("Rahul Verma", "Lucknow", "226001"),
    ("Ananya Iyer", "Chennai", "600028"),
    ("Mohammed Asif", "Hyderabad", "500034"),
    ("Sneha Patil", "Pune", "411038"),
    ("Arjun Nair", "Kochi", "682016"),
    ("Kavya Reddy", "Bengaluru", "560076"),
    ("Vikram Singh", "Chandigarh", "160017"),
    ("Pooja Gupta", "Indore", "452001"),
    ("Rohan Das", "Kolkata", "700029"),
    ("Meera Joshi", "Ahmedabad", "380009"),
    ("Sahil Khan", "Delhi", "110025"),
    ("Divya Menon", "Thiruvananthapuram", "695004"),
    ("Karan Mehta", "Mumbai", "400053"),
    ("Neha Kulkarni", "Nagpur", "440010"),
    ("Aditya Rao", "Mysuru", "570009"),
    ("Ritu Agarwal", "Kanpur", "208001"),
    ("Imran Shaikh", "Surat", "395007"),
    ("Lakshmi Pillai", "Coimbatore", "641002"),
    ("Harsh Tiwari", "Patna", "800001"),
]

COURIERS = [("Delhivery", "DL"), ("Ekart", "EK"), ("Blue Dart", "BD"), ("Shadowfax", "SF")]
HUBS = ["Bhiwandi", "Gurugram", "Bengaluru", "Kolkata"]


def as_dt(d: date) -> datetime:
    """MongoDB stores datetimes, not dates: use UTC midnight of that day."""
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def build_documents() -> dict[str, list[dict]]:
    """Pure function: the full store as documents, identical on every call. No database."""
    rng = random.Random(42)
    sellers = [
        {
            "seller_id": SELLER_ID,
            "name": "Desi Threads",
            "support_tone": "warm, polite, concise",  # used by the system prompt in Phase 1
            "languages": ["en", "hi"],
            # Phase 10: the seller's WhatsApp Business number (fake IDs for local testing;
            # a real seller gets these from WhatsApp Manager during onboarding)
            "whatsapp": {
                "phone_number_id": "PNID-DESI-THREADS",
                "display_phone": "+91 98000 00000",
                "approvers": ["919800000099"],  # who may approve returns from WhatsApp
            },
        }
    ]

    customers = []
    city_of = {}
    for i, (name, city, pincode) in enumerate(CUSTOMERS, start=1):
        cid = f"CUST-{i:03d}"
        city_of[cid] = city
        phone = f"+91 98{i:03d} {10000 + i * 137:05d}"
        customers.append(
            {
                "customer_id": cid,
                "seller_id": SELLER_ID,
                "name": name,
                "phone": phone,
                "phone_digits": phone_digits(phone),
                "email": name.lower().replace(" ", ".") + "@example.com",
                "city": city,
                "pincode": pincode,
            }
        )
    customer_ids = [c["customer_id"] for c in customers]

    statuses = [s for s, n in STATUS_PLAN.items() for _ in range(n)]
    rng.shuffle(statuses)

    orders = []
    for n, status in enumerate(statuses, start=1):
        order_id = f"ORD-{1000 + n}"
        # The first 3 customers get extra orders: ambiguous "where is my order?" cases.
        customer_id = customer_ids[n % 3] if n % 4 == 0 else rng.choice(customer_ids)
        name, category, price = rng.choice(PRODUCTS)
        on_sale = rng.random() < 0.25
        amount = int(price * 0.7) if on_sale else price
        payment = "cod" if rng.random() < 0.45 else "prepaid"

        age_days = {
            "placed": rng.randint(0, 1),
            "shipped": rng.randint(2, 6),
            "out_for_delivery": rng.randint(3, 6),
            "delivered": rng.randint(4, 20),
            "rto": rng.randint(10, 20),
            "cancelled": rng.randint(1, 10),
        }[status]
        created = TODAY - timedelta(days=age_days)
        delivered = None
        if status == "delivered":
            # Spread deliveries so some are inside the 7-day return window, some outside.
            delivered = TODAY - timedelta(days=rng.randint(0, age_days - 3))

        order = {
            "order_id": order_id,
            "seller_id": SELLER_ID,
            "customer_id": customer_id,
            "product_name": name,
            "category": category,
            "on_sale": on_sale,
            "amount_inr": amount,
            "payment_mode": payment,
            "status": status,
            "created_at": as_dt(created),
            "delivered_at": as_dt(delivered) if delivered else None,
            "shipment": None,  # placed and cancelled orders never shipped
        }
        orders.append(order)
        if status in ("placed", "cancelled"):
            continue

        courier, prefix = rng.choice(COURIERS)
        awb = f"{prefix}{rng.randint(10**9, 10**10 - 1)}"
        city = city_of[customer_id]
        if status == "shipped":
            # Every 4th shipped order is late: its ETA is already in the past.
            late = n % 4 == 1
            eta = TODAY - timedelta(days=1) if late else TODAY + timedelta(days=rng.randint(1, 4))
            ship = ("in_transit", rng.choice(HUBS), TODAY - timedelta(days=1), eta)
        elif status == "out_for_delivery":
            ship = ("out_for_delivery", city, TODAY, TODAY)
        elif status == "delivered":
            ship = ("delivered", city, delivered, None)
        else:  # rto
            ship = ("rto_in_transit", rng.choice(HUBS), TODAY - timedelta(days=2), None)
        ship_status, scan_city, scan_at, eta = ship
        order["shipment"] = {
            "awb": awb,
            "courier": courier,
            "status": ship_status,
            "last_scan_city": scan_city,
            "last_scan_at": as_dt(scan_at),
            "eta": as_dt(eta) if eta else None,
        }

    # A few existing returns, so "what's the status of my return?" has answers.
    delivered_orders = sorted(
        (o for o in orders if o["status"] == "delivered"), key=lambda o: o["order_id"]
    )
    returns = [
        {
            "return_id": f"RET-{i:03d}",
            "seller_id": SELLER_ID,
            "order_id": o["order_id"],
            "reason": ["size too small", "colour different", "damaged"][i - 1],
            "status": ["pending_approval", "approved", "refunded"][i - 1],
            "created_at": o["delivered_at"],
        }
        for i, o in enumerate(delivered_orders[:3], start=1)
    ]

    return {"sellers": sellers, "customers": customers, "orders": orders, "returns": returns}


def build_tenant(seller_id: str, name: str, awb_prefix: str = "X") -> dict[str, list[dict]]:
    """A second store for multi-tenant tests (Phase 11): a copy of Desi Threads with the SAME
    order IDs, customer IDs and phone numbers, under another seller. The hardest isolation
    case: Priya's phone and ORD-1012 exist in both stores, so any query missing seller_id
    shows up. AWBs differ (they are courier-wide, so unique across sellers)."""
    import copy

    docs = copy.deepcopy(build_documents())
    for rows in docs.values():
        for d in rows:
            d["seller_id"] = seller_id
    seller = docs["sellers"][0]
    seller.update(name=name, support_tone="friendly, brief")
    seller["whatsapp"] = {
        "phone_number_id": f"PNID-{seller_id.upper()}",
        "display_phone": "+91 97000 00000",
        "approvers": ["919700000099"],
    }
    for order in docs["orders"]:
        order["amount_inr"] += 100  # so a leak is visible in amounts too
        if order["shipment"]:
            order["shipment"]["awb"] = awb_prefix + order["shipment"]["awb"]
    return docs


def seed(db: Database, validators: bool = True, documents: dict | None = None) -> None:
    """Replace one seller's store with the seeded documents (other sellers are untouched)."""
    ensure_schema(db, validators=validators)
    documents = documents or build_documents()
    seller_id = documents["sellers"][0]["seller_id"]
    for name, docs in documents.items():
        db[name].delete_many({"seller_id": seller_id})  # re-seeding: clean, identical store
        # insert_many adds an _id to each dict, so insert copies: keep our documents clean
        db[name].insert_many([dict(d) for d in docs])


if __name__ == "__main__":
    load_dotenv()
    database = get_db()
    seed(database)
    print(f"Seeded 50 orders into MongoDB database '{database.name}'")

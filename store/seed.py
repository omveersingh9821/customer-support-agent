"""Seed the fake store with 50 orders for one seller.

Deterministic: a fixed random seed and a fixed "today", so every run (and every
test, and every eval in later phases) sees exactly the same data.

The data is built to contain the tricky cases a support agent must handle:
delayed shipments, RTO, COD vs prepaid, sale and innerwear items (non-returnable),
deliveries inside and outside the 7-day return window, and customers with
several open orders (so "where is my order?" is ambiguous).

Run:  uv run python -m store.seed
"""

import random
import sys
from datetime import date, timedelta

from store.db import connect, db_path, init_schema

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


def seed(path: str | None = None) -> None:
    rng = random.Random(42)
    conn = connect(path)
    init_schema(conn)
    for table in ("returns", "shipments", "orders", "customers", "sellers"):
        conn.execute(f"DELETE FROM {table}")  # re-seeding gives a clean, identical store

    conn.execute(
        "INSERT INTO sellers VALUES (?, ?, ?, ?)",
        (SELLER_ID, "Desi Threads", "warm, polite, concise", "en,hi"),
    )

    customer_ids = []
    city_of = {}
    for i, (name, city, pincode) in enumerate(CUSTOMERS, start=1):
        cid = f"CUST-{i:03d}"
        customer_ids.append(cid)
        city_of[cid] = city
        phone = f"+91 98{i:03d} {10000 + i * 137:05d}"
        email = name.lower().replace(" ", ".") + "@example.com"
        conn.execute(
            "INSERT INTO customers VALUES (?, ?, ?, ?, ?, ?, ?)",
            (cid, SELLER_ID, name, phone, email, city, pincode),
        )

    statuses = [s for s, n in STATUS_PLAN.items() for _ in range(n)]
    rng.shuffle(statuses)

    for n, status in enumerate(statuses, start=1):
        order_id = f"ORD-{1000 + n}"
        # The first 3 customers get extra orders: ambiguous "where is my order?" cases.
        customer_id = customer_ids[n % 3] if n % 4 == 0 else rng.choice(customer_ids)
        name, category, price = rng.choice(PRODUCTS)
        on_sale = 1 if rng.random() < 0.25 else 0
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
        delivered_at = None
        if status == "delivered":
            # Spread deliveries so some are inside the 7-day return window, some outside.
            delivered_at = (TODAY - timedelta(days=rng.randint(0, age_days - 3))).isoformat()

        conn.execute(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                SELLER_ID,
                customer_id,
                name,
                category,
                on_sale,
                amount,
                payment,
                status,
                created.isoformat(),
                delivered_at,
            ),
        )

        if status in ("placed", "cancelled"):
            continue  # no shipment yet / never shipped

        courier, prefix = rng.choice(COURIERS)
        awb = f"{prefix}{rng.randint(10**9, 10**10 - 1)}"
        city = city_of[customer_id]
        if status == "shipped":
            # Every 4th shipped order is late: its ETA is already in the past.
            late = n % 4 == 1
            eta = TODAY - timedelta(days=1) if late else TODAY + timedelta(days=rng.randint(1, 4))
            row = ("in_transit", rng.choice(HUBS), TODAY - timedelta(days=1), eta)
        elif status == "out_for_delivery":
            row = ("out_for_delivery", city, TODAY, TODAY)
        elif status == "delivered":
            row = ("delivered", city, date.fromisoformat(delivered_at), None)
        else:  # rto
            row = ("rto_in_transit", rng.choice(HUBS), TODAY - timedelta(days=2), None)
        ship_status, scan_city, scan_at, eta = row
        conn.execute(
            "INSERT INTO shipments VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                awb,
                order_id,
                courier,
                ship_status,
                scan_city,
                scan_at.isoformat(),
                eta.isoformat() if eta else None,
            ),
        )

    # A few existing returns, so "what's the status of my return?" has answers.
    delivered = conn.execute(
        "SELECT order_id, delivered_at FROM orders WHERE status = 'delivered' ORDER BY order_id"
    ).fetchall()
    for i, (order_id, delivered_at) in enumerate(delivered[:3], start=1):
        conn.execute(
            "INSERT INTO returns VALUES (?, ?, ?, ?, ?)",
            (
                f"RET-{i:03d}",
                order_id,
                ["size too small", "colour different", "damaged"][i - 1],
                ["pending_approval", "approved", "refunded"][i - 1],
                delivered_at,
            ),
        )

    conn.commit()
    conn.close()


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else db_path()
    seed(target)
    print(f"Seeded 50 orders into {target}")

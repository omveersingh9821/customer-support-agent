"""Store backend: the seeded MongoDB fake store. Every query is filtered by seller_id."""

from pymongo.database import Database

from store.db import phone_digits


class MongoStore:
    platform = "fake"

    def __init__(self, db: Database, seller_id: str):
        self.db, self.seller_id = db, seller_id

    def find_customer(self, phone: str) -> dict | None:
        c = self.db.customers.find_one(
            {"seller_id": self.seller_id, "phone_digits": phone_digits(phone)}, {"_id": 0}
        )
        return c and {k: c[k] for k in ("customer_id", "name", "email", "city")}

    def customer_orders(self, customer_id: str, limit: int = 10) -> list[dict]:
        return list(
            self.db.orders.find(
                {"seller_id": self.seller_id, "customer_id": customer_id}, {"_id": 0}
            )
            .sort("created_at", -1)
            .limit(limit)
        )

    def count_orders(self, customer_id: str) -> int:
        return self.db.orders.count_documents(
            {"seller_id": self.seller_id, "customer_id": customer_id}
        )

    def get_order(self, customer_id: str, order_id: str) -> dict | None:
        return self.db.orders.find_one(
            {"seller_id": self.seller_id, "customer_id": customer_id, "order_id": order_id},
            {"_id": 0},
        )

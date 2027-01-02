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

    # ---- facts for workflows (Phase 5) ----

    def existing_return(self, order_id: str) -> dict | None:
        r = self.db.returns.find_one(
            {"seller_id": self.seller_id, "order_id": order_id}, {"_id": 0}
        )
        return r and {"return_id": r["return_id"], "status": r["status"]}

    def list_returns(self, customer_id: str) -> list[dict]:
        own = [o["order_id"] for o in self.customer_orders(customer_id, 100)]
        return list(
            self.db.returns.find(
                {"seller_id": self.seller_id, "order_id": {"$in": own}}, {"_id": 0}
            ).sort("created_at", -1)
        )

    # ---- WRITES (Phase 5): only the approval workflow may call these ----

    def create_return(
        self, customer_id: str, order_id: str, reason: str, resolution: str, key: str
    ) -> dict:
        """Idempotent: the same key (the action id) always returns the same return."""
        done = self.db.returns.find_one(
            {"seller_id": self.seller_id, "idempotency_key": key}, {"_id": 0}
        )
        if done:
            return done | {"already_done": True}
        if self.get_order(customer_id, order_id) is None:
            raise LookupError(f"order {order_id} not found for this customer")
        from datetime import timedelta

        from connectors.common import store_today
        from store.seed import as_dt

        pickup = store_today() + timedelta(days=2)
        if pickup.weekday() == 6:  # no pickups on Sunday
            pickup += timedelta(days=1)
        number = self.db.returns.count_documents({"seller_id": self.seller_id}) + 1
        doc = {
            "return_id": f"RET-{number:03d}",
            "seller_id": self.seller_id,
            "order_id": order_id,
            "customer_id": customer_id,
            "reason": reason,
            "resolution": resolution,
            "status": "pickup_scheduled",
            "pickup_date": as_dt(pickup),
            "pickup_courier": "Delhivery",
            "idempotency_key": key,
            "created_at": as_dt(store_today()),
        }
        self.db.returns.insert_one(dict(doc))
        return doc

    def cancel_order(self, customer_id: str, order_id: str, key: str) -> dict:
        order = self.get_order(customer_id, order_id)
        if order is None:
            raise LookupError(f"order {order_id} not found for this customer")
        if order["status"] == "cancelled":
            return {
                "order_id": order_id,
                "status": "cancelled",
                "already_done": order.get("cancel_key") == key,
            }
        if order["status"] != "placed":
            return {"order_id": order_id, "status": order["status"], "error": "not_cancellable"}
        from connectors.common import store_today
        from store.seed import as_dt

        self.db.orders.update_one(
            {"seller_id": self.seller_id, "order_id": order_id, "status": "placed"},
            {
                "$set": {
                    "status": "cancelled",
                    "cancelled_at": as_dt(store_today()),
                    "cancel_key": key,
                }
            },
        )
        return {"order_id": order_id, "status": "cancelled"}

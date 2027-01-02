"""Tenant scoping (Phase 11): one seller's view of the database.

MongoDB has no row-level security, so a forgotten `seller_id` in one query would show
one seller another seller's customers. This wrapper makes forgetting impossible for code
that uses it: every read gets `seller_id` added to its filter, every write gets it
stamped on, a filter naming another seller raises, and collections it doesn't know are
refused (deny by default).

    t = TenantDB(db, "kala-kosh")
    t.orders.find({"status": "delivered"})      # -> {"status": ..., "seller_id": "kala-kosh"}
    t.orders.find({"seller_id": "desi-threads"})   # -> TenantViolation
    t.sellers                                       # -> TenantViolation (use t.seller())

The seller portal (app/seller_api.py) only ever sees a TenantDB. The isolation tests
(tests/test_tenant_isolation.py) prove it with two fully loaded sellers.
"""

from pymongo.collection import Collection
from pymongo.database import Database

TENANT_COLLECTIONS = frozenset(
    {
        "customers", "orders", "returns",                       # the store
        "policy_docs", "policy_chunks", "policy_gaps", "faq_suggestions",
        "conversations", "messages", "traces", "feedback", "chat_photos",
        "pending_actions", "store_updates", "handoffs", "customer_profiles",
        "channel_sessions", "wa_inbound", "wa_outbox", "cod_confirmations",
        "usage", "alerts", "onboarding_tests",
    }
)  # fmt: skip


class TenantViolation(Exception):
    """A query tried to reach outside its seller. Always a bug: never catch and continue."""


def _scope(filter_: dict | None, seller_id: str) -> dict:
    f = dict(filter_ or {})
    if "seller_id" in f and f["seller_id"] != seller_id:
        raise TenantViolation(f"query for seller {f['seller_id']!r} inside {seller_id!r}")
    f["seller_id"] = seller_id
    return f


def _stamp(doc: dict, seller_id: str) -> dict:
    if doc.get("seller_id", seller_id) != seller_id:
        raise TenantViolation(f"write for seller {doc['seller_id']!r} inside {seller_id!r}")
    return {**doc, "seller_id": seller_id}


def _check_update(update: dict, seller_id: str) -> dict:
    """An update may not move a document to another seller."""
    for op in ("$set", "$setOnInsert"):
        if update.get(op, {}).get("seller_id", seller_id) != seller_id:
            raise TenantViolation("update would change seller_id")
    if "seller_id" in update.get("$unset", {}) or "seller_id" in update.get("$rename", {}):
        raise TenantViolation("update would remove seller_id")
    return update


class TenantCollection:
    def __init__(self, collection: Collection, seller_id: str):
        self._c, self.seller_id = collection, seller_id
        self.name = collection.name

    # reads
    def find(self, filter=None, *args, **kwargs):
        return self._c.find(_scope(filter, self.seller_id), *args, **kwargs)

    def find_one(self, filter=None, *args, **kwargs):
        return self._c.find_one(_scope(filter, self.seller_id), *args, **kwargs)

    def count_documents(self, filter=None, **kwargs):
        return self._c.count_documents(_scope(filter, self.seller_id), **kwargs)

    def distinct(self, key, filter=None, **kwargs):
        return self._c.distinct(key, _scope(filter, self.seller_id), **kwargs)

    def aggregate(self, pipeline, **kwargs):
        # $match first, so no later stage ever sees another seller's documents
        return self._c.aggregate([{"$match": {"seller_id": self.seller_id}}, *pipeline], **kwargs)

    # writes
    def insert_one(self, doc, **kwargs):
        return self._c.insert_one(_stamp(doc, self.seller_id), **kwargs)

    def insert_many(self, docs, **kwargs):
        return self._c.insert_many([_stamp(d, self.seller_id) for d in docs], **kwargs)

    def update_one(self, filter, update, **kwargs):
        return self._c.update_one(
            _scope(filter, self.seller_id), _check_update(update, self.seller_id), **kwargs
        )

    def update_many(self, filter, update, **kwargs):
        return self._c.update_many(
            _scope(filter, self.seller_id), _check_update(update, self.seller_id), **kwargs
        )

    def find_one_and_update(self, filter, update, **kwargs):
        return self._c.find_one_and_update(
            _scope(filter, self.seller_id), _check_update(update, self.seller_id), **kwargs
        )

    def delete_one(self, filter, **kwargs):
        return self._c.delete_one(_scope(filter, self.seller_id), **kwargs)

    def delete_many(self, filter, **kwargs):
        return self._c.delete_many(_scope(filter, self.seller_id), **kwargs)

    def __getattr__(self, name):
        raise TenantViolation(f"{self.name}.{name} is not available through the tenant layer")


class TenantDB:
    """A database handle that can only see one seller."""

    def __init__(self, db: Database, seller_id: str):
        if not seller_id:
            raise TenantViolation("no seller_id")
        self._db, self.seller_id = db, seller_id

    def __getattr__(self, name: str) -> TenantCollection:
        if name.startswith("_"):
            raise AttributeError(name)
        if name not in TENANT_COLLECTIONS:
            raise TenantViolation(f"collection {name!r} is not tenant-scoped")
        return TenantCollection(self._db[name], self.seller_id)

    __getitem__ = __getattr__

    def seller(self) -> dict:
        """This seller's own record (the sellers collection is otherwise off limits)."""
        return self._db.sellers.find_one({"seller_id": self.seller_id}, {"_id": 0}) or {}

    def update_seller(self, changes: dict) -> None:
        if "seller_id" in changes:
            raise TenantViolation("seller_id can't change")
        self._db.sellers.update_one({"seller_id": self.seller_id}, {"$set": changes})

    def owns_conversation(self, conversation_id: str) -> bool:
        return bool(self.conversations.find_one({"conversation_id": conversation_id}, {"_id": 1}))

    @property
    def raw(self) -> Database:
        """For code that scopes itself (the agent's tools, the workflow). Use only after
        checking ownership, e.g. owns_conversation()."""
        return self._db

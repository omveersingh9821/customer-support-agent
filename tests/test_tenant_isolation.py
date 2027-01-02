"""Tenant isolation (Phase 11): two sellers, one database, nothing crosses.

The second seller (Kala Kosh) is a copy of Desi Threads with the SAME order IDs, customer
IDs and phone numbers (store/seed.py build_tenant) and amounts +₹100. So "Priya, ORD-1012"
exists in both stores, and any query missing seller_id returns the wrong seller's data,
which these tests see in the amount.

Runs in CI with the rest of the offline suite (and as its own named step).
"""

from datetime import UTC, datetime

import mongomock
import pytest
from fastapi.testclient import TestClient

from agent import chat, memory, metering, tools
from app.main import app
from channels import worker
from onboarding import service, testgen
from rag import embeddings
from rag import store as rag_store
from store import db as store
from store.seed import build_tenant, seed
from store.tenant import TenantDB, TenantViolation
from tests.test_channels import deliver
from tests.test_loop import ScriptedClaude, text, tool_use
from tests.test_rag import fake_embed

DESI, KALA = "desi-threads", "kala-kosh"
AWB = {DESI: "EK1405126228", KALA: "KKEK1405126228"}  # Priya's ORD-1012 in each store
PRIYA_PHONE, ORDER = "98001 10137", "ORD-1012"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(embeddings, "embed", fake_embed)
    monkeypatch.delenv("WHATSAPP_TOKEN", raising=False)
    monkeypatch.delenv("WHATSAPP_APP_SECRET", raising=False)
    from cryptography.fernet import Fernet

    monkeypatch.setenv("SECRETS_KEY", Fernet.generate_key().decode())  # a fresh key per test


@pytest.fixture
def two(mongo_db):
    """Desi Threads (seeded by mongo_db) + Kala Kosh, each with its own policy."""
    seed(mongo_db, validators=False, documents=build_tenant(KALA, "Kala Kosh", awb_prefix="KK"))
    rag_store.ingest(
        mongo_db,
        DESI,
        "returns.md",
        b"# Desi returns\n\n## Window\n\nReturn within 7 days of delivery.\n",
    )
    rag_store.ingest(
        mongo_db,
        KALA,
        "returns.md",
        b"# Kala returns\n\n## Window\n\nReturn within 15 days. Kala Kosh only.\n",
    )
    return mongo_db


def amount(db, seller, order_id=ORDER):
    return db.orders.find_one({"seller_id": seller, "order_id": order_id})["amount_inr"]


# ---------------------------------------------------------------- the tenant layer


def test_tenant_db_scopes_every_read_and_stamps_every_write(two):
    t = TenantDB(two, KALA)
    assert t.orders.count_documents({}) == 50  # not 100
    assert t.orders.find_one({"order_id": ORDER})["amount_inr"] == amount(two, KALA)
    assert {o["seller_id"] for o in t.orders.find({"status": "delivered"})} == {KALA}
    t.alerts.insert_one({"key": "x"})
    assert two.alerts.find_one({"key": "x"})["seller_id"] == KALA
    t.orders.update_many({}, {"$set": {"note": "k"}})
    assert two.orders.count_documents({"note": "k"}) == 50
    assert two.orders.count_documents({"seller_id": DESI, "note": "k"}) == 0
    rows = list(t.orders.aggregate([{"$group": {"_id": None, "n": {"$sum": 1}}}]))
    assert rows[0]["n"] == 50  # $match on seller_id runs first


def test_tenant_db_refuses_anything_that_reaches_outside(two):
    t = TenantDB(two, KALA)
    with pytest.raises(TenantViolation):
        t.orders.find_one({"seller_id": DESI, "order_id": ORDER})
    with pytest.raises(TenantViolation):
        t.orders.insert_one({"seller_id": DESI, "order_id": "ORD-1"})
    with pytest.raises(TenantViolation):
        t.orders.update_one({"order_id": ORDER}, {"$set": {"seller_id": DESI}})
    with pytest.raises(TenantViolation):
        t.orders.update_one({"order_id": ORDER}, {"$unset": {"seller_id": ""}})
    with pytest.raises(TenantViolation):
        t.sellers.find_one({})  # deny by default: only t.seller() for its own record
    with pytest.raises(TenantViolation):
        t.orders.drop()  # anything not wrapped is refused
    with pytest.raises(TenantViolation):
        TenantDB(two, "")


# ---------------------------------------------------------------- the store and the agent


def test_same_order_id_and_phone_in_two_stores_stay_apart(two):
    assert amount(two, KALA) == amount(two, DESI) + 100
    assert store.get_order(two, ORDER, KALA)["amount_inr"] == amount(two, KALA)
    assert store.get_order(two, ORDER, DESI)["amount_inr"] == amount(two, DESI)
    assert store.find_customer_by_phone(two, PRIYA_PHONE, KALA)["seller_id"] == KALA
    assert len(store.list_orders(two, KALA)) == 50
    assert store.store_summary(two, datetime(2026, 12, 31, tzinfo=UTC), KALA)["orders"] == 50


def test_the_agents_tools_only_see_their_own_seller(two):
    for seller in (DESI, KALA):
        ctx = tools.ToolContext(db=two, seller_id=seller)
        assert tools.verify_customer(ctx, PRIYA_PHONE, order_id=ORDER)["verified"] is True
        got = tools.execute(ctx, "get_order", {"order_id": ORDER})[0]
        assert str(amount(two, seller)) in str(got)
        assert str(amount(two, DESI if seller == KALA else KALA)) not in str(got)


def test_policy_search_never_returns_another_sellers_policy(two):
    desi = rag_store.search(two, DESI, "how many days to return", k=5)
    kala = rag_store.search(two, KALA, "how many days to return", k=5)
    assert desi and not any("Kala" in h["text"] or "15 days" in h["text"] for h in desi)
    assert kala and all("Kala" in h["text"] for h in kala)


def test_a_conversation_id_from_another_seller_is_not_found(two, monkeypatch):
    monkeypatch.setattr(chat, "open_stream", ScriptedClaude([([text("Hello!")], "end_turn")]))
    cid = chat.run_turn(two, "hi", None, DESI)["conversation_id"]
    with pytest.raises(chat.ChatError) as e:
        chat.run_turn(two, "hi again", cid, KALA)  # Kala's API, Desi's chat ID
    assert e.value.status == 404
    assert two.messages.count_documents({"conversation_id": cid, "role": "user"}) == 1


def test_whatsapp_messages_reach_the_seller_whose_number_they_were_sent_to(two, monkeypatch):
    monkeypatch.setattr(chat, "open_stream", ScriptedClaude([([text("Hi!")], "end_turn")]))
    deliver(two, "919800110137", "hello", seller_id=KALA)
    worker.process_pending(two)
    c = two.conversations.find_one({"channel": "whatsapp"})
    assert c["seller_id"] == KALA


def test_shopper_memory_is_per_seller(two, monkeypatch):
    two.customer_profiles.insert_one(
        {
            "seller_id": DESI,
            "customer_id": "CUST-001",
            "facts": ["prefers Hindi"],
            "preferred_language": "hi",
            "history": [],
            "last_contact": datetime.now(UTC),
        }
    )
    assert memory.profile_brief(two, DESI, "CUST-001")
    assert memory.profile_brief(two, KALA, "CUST-001") is None  # same customer ID, other store


# ---------------------------------------------------------------- the query auditor

AUDITED = {
    "customers",
    "orders",
    "returns",
    "customer_profiles",
    "policy_chunks",
    "policy_docs",
    "usage",
    "alerts",
    "onboarding_tests",
}


@pytest.fixture
def audit(monkeypatch):
    """Records the filter of every query on a tenant collection (mongomock level, so it sees
    what the code really sends, whatever module it's in)."""
    seen: list[tuple[str, str, dict]] = []
    C = mongomock.collection.Collection
    for method in (
        "find",
        "find_one",
        "count_documents",
        "update_one",
        "update_many",
        "delete_one",
        "delete_many",
        "find_one_and_update",
        "distinct",
    ):
        original = getattr(C, method)

        def wrapped(self, *args, _m=method, _o=original, **kw):
            if self.name in AUDITED:
                f = (
                    args[1]
                    if _m == "distinct" and len(args) > 1
                    else args[0]
                    if args and _m != "distinct"
                    else kw.get("filter")
                )
                seen.append((self.name, _m, dict(f or {})))
            return _o(self, *args, **kw)

        monkeypatch.setattr(C, method, wrapped)
    return seen


def test_every_query_on_tenant_data_carries_seller_id(two, monkeypatch, audit):
    """A full shopper turn (verify, orders, order, tracking, policy search) for each seller,
    plus the console's store views. Any query without seller_id fails here."""
    for seller in (DESI, KALA):
        monkeypatch.setattr(
            chat,
            "open_stream",
            ScriptedClaude(
                [
                    (
                        [tool_use("t1", "verify_customer", phone=PRIYA_PHONE, order_id=ORDER)],
                        "tool_use",
                    ),
                    ([tool_use("t2", "list_orders")], "tool_use"),
                    ([tool_use("t3", "get_order", order_id=ORDER)], "tool_use"),
                    ([tool_use("t4", "get_tracking", awb=AWB[seller])], "tool_use"),
                    ([tool_use("t5", "search_policies", query="return window")], "tool_use"),
                    ([text("All done.")], "end_turn"),
                ]
            ),
        )
        assert chat.run_turn(two, "where is ORD-1012? 98001 10137", None, seller)["reply"]
        store.list_orders(two, seller, search="priya")
        store.get_order(two, ORDER, seller)
        metering.usage(two, seller)
    assert len(audit) > 20
    leaks = [(c, m, f) for c, m, f in audit if "seller_id" not in f]
    assert leaks == []


# ---------------------------------------------------------------- the seller portal


@pytest.fixture
def portal(api_db, monkeypatch):
    monkeypatch.setattr(chat, "open_stream", ScriptedClaude([([text("Hello!")], "end_turn")]))
    client = TestClient(app)

    def new_seller(name):
        r = client.post("/api/portal/signup", json={"name": name})
        assert r.status_code == 200
        return r.json()["seller_id"], {"Authorization": f"Bearer {r.json()['key']}"}

    return client, new_seller


def test_a_seller_key_only_ever_sees_its_own_seller(portal, api_db):
    client, new_seller = portal
    a_id, a = new_seller("Alpha Sarees")
    b_id, b = new_seller("Beta Bags")
    client.post("/api/portal/store", json={"platform": "demo"}, headers=a)
    client.post("/api/portal/store", json={"platform": "demo"}, headers=b)
    a_chat = client.post("/api/portal/chat", json={"message": "hi"}, headers=a).json()
    client.post("/api/portal/chat", json={"message": "hello"}, headers=b)

    mine = client.get("/api/portal/conversations", headers=b).json()
    assert len(mine) == 1 and mine[0]["seller_id"] == b_id
    other = f"/api/portal/conversations/{a_chat['conversation_id']}"
    assert client.get(other, headers=b).status_code == 404  # not 403: don't confirm it exists
    assert client.get(other, headers=a).status_code == 200
    # Beta can't continue Alpha's chat through the preview either
    r = client.post(
        "/api/portal/chat",
        headers=b,
        json={"message": "x", "conversation_id": a_chat["conversation_id"]},
    )
    assert r.status_code == 404
    assert (
        client.get("/api/portal/me", headers={"Authorization": "Bearer sk_seller_nope"}).status_code
        == 401
    )
    assert client.get("/api/portal/me").status_code == 401
    assert api_db.seller_keys.find_one({"seller_id": a_id})["key_hash"] != a["Authorization"]


def test_a_seller_cannot_decide_another_sellers_request(portal, api_db):
    client, new_seller = portal
    _, a = new_seller("Alpha Sarees")
    api_db.pending_actions.insert_one(
        {"action_id": "ACT-DESI1", "seller_id": DESI, "status": "pending_approval"}
    )
    r = client.post("/api/portal/actions/ACT-DESI1/decide", json={"approve": True}, headers=a)
    assert r.status_code == 404
    assert api_db.pending_actions.find_one({"action_id": "ACT-DESI1"})["status"] == (
        "pending_approval"
    )
    assert client.get("/api/portal/actions", headers=a).json() == []


def test_a_whatsapp_number_can_belong_to_only_one_seller(portal, api_db):
    client, new_seller = portal
    _, a = new_seller("Alpha Sarees")
    taken = {"phone_number_id": "PNID-DESI-THREADS", "approvers": ["919811111111"]}
    r = client.post("/api/portal/whatsapp", json=taken, headers=a)
    assert r.status_code == 409


def test_a_sellers_store_token_is_stored_encrypted_and_never_returned(portal, api_db):
    client, new_seller = portal
    a_id, a = new_seller("Alpha Sarees")
    token = "shpat_" + "a1" * 16
    r = client.post(
        "/api/portal/store",
        headers=a,
        json={"platform": "shopify", "shop_domain": "alpha.myshopify.com", "token": token},
    )
    assert r.status_code == 200 and token not in r.text
    saved = api_db.sellers.find_one({"seller_id": a_id})["store"]
    assert token not in str(saved) and saved["token_enc"]
    assert token not in client.get("/api/portal/me", headers=a).text
    from connectors.store_server import backend_from_config

    used = backend_from_config(api_db, a_id).headers["X-Shopify-Access-Token"]
    assert used == token  # decrypted only when the store is called


# ---------------------------------------------------------------- metering


def test_spend_cap_hands_off_without_a_model_call_and_only_for_that_seller(two, monkeypatch):
    fake = ScriptedClaude([([text("Hi!")], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    two.sellers.update_one({"seller_id": DESI}, {"$set": {"limits.monthly_inr": 100}})
    metering.record(two, DESI, "c0", 85.0)
    assert [a["key"].endswith(":80") for a in two.alerts.find({"seller_id": DESI})] == [True]
    metering.record(two, DESI, "c0", 20.0)  # 105 of 100
    r = chat.run_turn(two, "where is my order?", None, DESI)
    assert r["handoff"] == "spend_cap" and r["with_human"] and fake.calls == []
    assert two.handoffs.find_one({"seller_id": DESI, "reason": "spend_cap"})
    assert chat.run_turn(two, "hello", None, KALA)["reply"] == "Hi!"  # Kala is unaffected
    assert metering.usage(two, KALA)["turns"] == 1


# ---------------------------------------------------------------- onboarding


def test_onboarding_from_signup_to_live(portal, api_db, monkeypatch):
    client, new_seller = portal
    seller_id, key = new_seller("Chai Crafts")
    c = client.get("/api/portal/me", headers=key).json()["checklist"]
    assert c["status"] == "sandbox" and not c["ready"]
    # the widget refuses a seller that isn't live
    widget = client.post(f"/widget/{seller_id}/chat", json={"session": "s" * 20, "message": "hi"})
    assert widget.status_code == 403

    policy = b"# Chai returns\n\n## Window\n\nYou can return unopened tea within 10 days.\n"
    r = client.post(
        "/api/portal/policies", headers=key, files={"file": ("returns.md", policy, "text/markdown")}
    )
    assert r.status_code == 200
    assert (
        client.post("/api/portal/store", json={"platform": "demo"}, headers=key).status_code == 200
    )
    assert (
        client.put(
            "/api/portal/settings",
            headers=key,
            json={
                "tone": "cheerful",
                "business_hours": {"open": "10:00", "close": "19:00"},
                "monthly_cap_inr": 2000,
            },
        ).status_code
        == 200
    )
    assert client.post("/api/portal/go-live", headers=key).status_code == 409  # tests not run

    monkeypatch.setattr(
        testgen,
        "generate_policy_questions",
        lambda t, n: (
            [
                {
                    "id": "policy-01",
                    "category": "policy",
                    "turns": ["return tea?"],
                    "include": [["10 days"]],
                    "tools_any": [["search_policies"]],
                }
            ],
            0.5,
        ),
    )
    cases = client.post("/api/portal/tests/generate", headers=key).json()["cases"]
    assert 7 <= len(cases) <= 9 and cases[0]["turns"][0].startswith("Hi, where is my order ORD-")
    monkeypatch.setattr(
        testgen,
        "_run_one",
        lambda t, case: {
            "id": case["id"],
            "category": case["category"],
            "question": case["turns"][0],
            "reply": "ok",
            "passed": True,
            "failures": [],
            "conversation_id": None,
            "cost_inr": 1.0,
        },
    )
    run = client.post("/api/portal/tests/run", headers=key).json()
    assert run["pass_rate"] == 1.0

    live = client.post("/api/portal/go-live", headers=key).json()
    assert live["status"] == "live" and live["minutes_to_live"] is not None
    widget = client.post(f"/widget/{seller_id}/chat", json={"session": "s" * 20, "message": "hi"})
    assert widget.status_code == 200


def test_generated_facts_must_be_in_the_policy_text():
    section = "Return unopened items within 7 days. COD fee is ₹49 per order."
    assert testgen._grounded(["7 days", "a week"], section)
    assert not testgen._grounded(["30 days"], section)  # invented: the test is dropped
    import re

    seven = testgen._variants("7 days")
    assert any(re.search(v, "You have seven days", re.I) for v in seven)
    rupees = testgen._variants("₹49")
    assert any(re.search(v, "a fee of Rs. 49", re.I) for v in rupees)


def test_signup_picks_a_free_seller_id(api_db):
    a = service.signup(api_db, "Desi Threads", "warm", ["en"])  # the demo seller's name
    assert a["seller_id"] == "desi-threads-2"


def test_pilot_report_counts_wismo_and_returns_per_seller_without_sandbox(two, monkeypatch):
    from onboarding import pilot

    def wismo():
        return ScriptedClaude(
            [
                (
                    [tool_use("t1", "verify_customer", phone=PRIYA_PHONE, order_id=ORDER)],
                    "tool_use",
                ),
                ([tool_use("t2", "get_order", order_id=ORDER)], "tool_use"),
                ([text("Out for delivery today.")], "end_turn"),
            ]
        )

    for seller in (DESI, DESI, KALA):
        monkeypatch.setattr(chat, "open_stream", wismo())  # a fresh script per chat
        chat.run_turn(two, "where is ORD-1012? 98001 10137", None, seller)
    monkeypatch.setattr(chat, "open_stream", wismo())
    sandbox = chat.run_turn(two, "where is ORD-1012? 98001 10137", None, DESI)["conversation_id"]
    two.conversations.update_one({"conversation_id": sandbox}, {"$set": {"channel": "sandbox"}})
    w = pilot.weekly(two, DESI)
    assert w["wismo"] == {"tickets": 2, "resolved": 2, "rate": 1.0, "meets_target": True}
    assert w["returns"]["tickets"] == 0 and pilot.weekly(two, KALA)["wismo"]["tickets"] == 1

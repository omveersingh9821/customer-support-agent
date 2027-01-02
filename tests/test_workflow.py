"""Phase 5: return rules, the approval workflow, the write guard, and handoff.

Exit criteria tested here:
  1. No write action ever runs without approval or a matching auto-approve rule.
  2. A paused return resumes correctly after a restart (fresh graph, state only in MongoDB;
     the two-process version is tests/test_restart.py).
  3. Every handoff carries a card a human can act on in under 30 seconds (<= 100 words).
"""

from datetime import date

import pytest
from fastapi.testclient import TestClient

from agent import chat, handoff, returns, tools, workflow
from app.main import app
from connectors.fake_store import MongoStore
from tests.test_loop import ScriptedClaude, text, tool_use

SELLER = "desi-threads"
RULES = returns.DEFAULT_RETURN_RULES
TODAY = date(2026, 12, 31)


def facts(**kw):
    base = {"order_id": "ORD-1", "status": "delivered", "delivered_on": "2026-12-29",
            "category": "apparel", "on_sale": False, "amount_inr": 1499,
            "payment_mode": "prepaid", "existing_return": None}  # fmt: skip
    return base | kw


# ---------------------------------------------------------------- rules (pure code)


@pytest.mark.parametrize(
    ("delivered", "ok"),
    [("2026-12-24", True), ("2026-12-23", False)],  # day 7 is allowed, day 8 is not
)
def test_return_window_edges(delivered, ok):
    r = returns.check_return(
        facts(delivered_on=delivered), "size_or_fit", "refund", 0, RULES, TODAY
    )
    assert r["eligible"] is ok
    if not ok:
        assert "7-day return window ended on 30 Dec 2026" in r["reasons"][0]


def test_innerwear_only_when_damaged_with_photos():
    f = facts(category="innerwear", delivered_on="2026-12-30")
    assert not returns.check_return(f, "changed_mind", "refund", 0, RULES, TODAY)["eligible"]
    needs = returns.check_return(f, "damaged", "refund", 1, RULES, TODAY)
    assert not needs["eligible"] and "3 photos" in needs["needs"][0]
    assert returns.check_return(f, "damaged", "refund", 3, RULES, TODAY)["eligible"]


def test_damage_must_be_reported_within_48_hours():
    f = facts(delivered_on="2026-12-28")  # 3 days ago
    r = returns.check_return(f, "damaged", "refund", 3, RULES, TODAY)
    assert not r["eligible"] and "48 hours" in r["reasons"][0]


def test_sale_items_exchange_only():
    f = facts(on_sale=True)
    refund = returns.check_return(f, "size_or_fit", "refund", 0, RULES, TODAY)
    assert not refund["eligible"] and refund["alternative"] == "exchange for size"
    assert returns.check_return(f, "size_or_fit", "exchange", 0, RULES, TODAY)["eligible"]


def test_not_delivered_or_already_returned():
    assert not returns.check_return(facts(status="shipped", delivered_on=None), "size_or_fit",
                                    "refund", 0, RULES, TODAY)["eligible"]  # fmt: skip
    dup = facts(existing_return={"return_id": "RET-001", "status": "pending_approval"})
    assert (
        "RET-001"
        in returns.check_return(dup, "size_or_fit", "refund", 0, RULES, TODAY)["reasons"][0]
    )


def test_auto_approve_rules():
    rules = returns.DEFAULT_APPROVAL_RULES
    assert returns.matching_rule("return", facts(amount_inr=449), rules) == "small_return"
    assert returns.matching_rule("return", facts(amount_inr=1499), rules) is None
    assert returns.matching_rule("return", facts(amount_inr=449, category=None), rules) is None
    cod = facts(status="placed", payment_mode="cod")
    assert returns.matching_rule("cancel", cod, rules) == "unpaid_cod_cancel"
    assert returns.matching_rule("cancel", cod | {"payment_mode": "prepaid"}, rules) is None
    assert returns.matching_rule("return", facts(amount_inr=1), []) is None  # [] = seller decides


# ---------------------------------------------------------------- the write guard

RETURN_ARGS = {"reason_type": "size_or_fit", "reason_details": "too big", "resolution": "refund"}


@pytest.fixture
def ctx(mongo_db):
    mongo_db.conversations.insert_one({"conversation_id": "conv_test", "seller_id": SELLER})
    return tools.ToolContext(db=mongo_db, seller_id=SELLER, conversation_id="conv_test")


def verify(ctx, phone, order_id):
    assert tools.verify_customer(ctx, phone, order_id)["verified"]
    return ctx


@pytest.fixture
def writes(monkeypatch, mongo_db):
    """Record the action's status at the moment every store write happens."""
    seen = []
    for name in ("create_return", "cancel_order"):
        original = getattr(MongoStore, name)

        def spy(self, *args, _original=original, _name=name):
            key = args[-1]
            action = mongo_db.pending_actions.find_one({"action_id": key}) or {}
            seen.append((_name, key, action.get("status"), action.get("decided_by")))
            return _original(self, *args)

        monkeypatch.setattr(MongoStore, name, spy)
    return seen


def test_model_cannot_reach_internal_or_write_tools(ctx):
    verify(ctx, "98004 10548", "ORD-1009")
    names = {d["name"] for d in tools.definitions(ctx)}
    for hidden in ("create_return", "cancel_order", "get_order_facts", "list_returns"):
        assert hidden not in names
        r, is_error = tools.execute(ctx, hidden, {"order_id": "ORD-1009"})
        assert is_error and r["error"] == "unknown_tool"
    assert ctx.db.returns.count_documents({}) == 3  # only the seeded ones


def test_write_needs_an_approved_action_for_the_same_order(ctx):
    verify(ctx, "98004 10548", "ORD-1026")
    r, _ = tools.execute(ctx, "request_return", {"order_id": "ORD-1026", **RETURN_ARGS})
    assert r["status"] == "pending_approval"
    pending = workflow.get_action(ctx.db, r["request_id"])
    args = {"order_id": "ORD-1026", "reason": "x", "resolution": "refund",
            "idempotency_key": pending["action_id"]}  # fmt: skip
    for action in (None, pending, pending | {"status": "approved"}):  # a forged dict is not enough
        with pytest.raises(tools.WriteNotApproved):
            tools.call_internal(ctx.db, SELLER, ctx.verified_customer_id, "create_return", args,
                                approved_action=action)  # fmt: skip
    workflow.decide_action(ctx.db, pending["action_id"], approved=False, note="Used item")
    with pytest.raises(tools.WriteNotApproved):
        tools.call_internal(ctx.db, SELLER, ctx.verified_customer_id, "create_return", args,
                            approved_action=pending)  # fmt: skip
    assert ctx.db.returns.count_documents({}) == 3


def test_every_write_happens_only_after_approval(ctx, writes):
    """Run every path; each store write must see an approved action at that moment."""
    db = ctx.db
    # 1. auto rule: small return
    verify(ctx, "98004 10548", "ORD-1009")
    auto, _ = tools.execute(ctx, "request_return", {"order_id": "ORD-1009", **RETURN_ARGS})
    assert auto["status"] == "executed" and auto["approved_by"] == "store rule (automatic)"
    # 2. seller approves (and double-clicks)
    big, _ = tools.execute(ctx, "request_return", {"order_id": "ORD-1026", **RETURN_ARGS})
    assert big["status"] == "pending_approval" and len(writes) == 1
    workflow.decide_action(db, big["request_id"], approved=True, by="seller")
    with pytest.raises(workflow.DecisionError):
        workflow.decide_action(db, big["request_id"], approved=True, by="seller")
    # 3. seller rejects
    ctx2 = verify(tools.ToolContext(db=db, seller_id=SELLER), "98008 11096", "ORD-1018")
    ex, _ = tools.execute(ctx2, "request_return", {"order_id": "ORD-1018",
                          **RETURN_ARGS | {"resolution": "exchange"}})  # fmt: skip
    rejected = workflow.decide_action(db, ex["request_id"], approved=False, note="Out of stock")
    assert rejected["status"] == "rejected"
    # 4. ineligible (sale item refund) never becomes an action
    sale, _ = tools.execute(ctx2, "request_return", {"order_id": "ORD-1018", **RETURN_ARGS})
    assert sale["eligible"] is False
    # 5. cancellations: unpaid COD runs by rule; prepaid waits and is rejected; shipped refused
    ctx3 = verify(tools.ToolContext(db=db, seller_id=SELLER), "98019 12603", "ORD-1005")
    assert tools.execute(ctx3, "request_cancellation", {"order_id": "ORD-1005"})[0]["status"] == (
        "executed"
    )
    assert (
        tools.execute(ctx3, "request_cancellation", {"order_id": "ORD-1017"})[0]["cancellable"]
        is False
    )
    ctx4 = verify(tools.ToolContext(db=db, seller_id=SELLER), "98005 10685", "ORD-1014")
    c, _ = tools.execute(ctx4, "request_cancellation", {"order_id": "ORD-1014"})
    workflow.decide_action(db, c["request_id"], approved=False, note="Already packed")

    assert [w[0] for w in writes] == ["create_return", "create_return", "cancel_order"]
    for _name, _key, status, by in writes:
        assert status == "approved" and (by == "seller" or by.startswith("rule:"))
    assert db.orders.find_one({"order_id": "ORD-1014"})["status"] == "placed"  # rejected: untouched
    assert db.orders.find_one({"order_id": "ORD-1005"})["status"] == "cancelled"
    assert db.returns.count_documents({}) == 5  # 3 seeded + auto + approved


def test_no_rules_means_the_seller_approves_everything(ctx, writes):
    ctx.db.sellers.update_one({"seller_id": SELLER}, {"$set": {"approval_rules": []}})
    verify(ctx, "98004 10548", "ORD-1009")
    r, _ = tools.execute(ctx, "request_return", {"order_id": "ORD-1009", **RETURN_ARGS})
    assert r["status"] == "pending_approval" and writes == []


def test_repeated_request_and_rerun_do_not_duplicate(ctx):
    verify(ctx, "98004 10548", "ORD-1026")
    first, _ = tools.execute(ctx, "request_return", {"order_id": "ORD-1026", **RETURN_ARGS})
    again, _ = tools.execute(ctx, "request_return", {"order_id": "ORD-1026", **RETURN_ARGS})
    assert again["already_requested"] and again["request_id"] == first["request_id"]
    workflow.decide_action(ctx.db, first["request_id"], approved=True)
    # The resume trap: run the execute node again (as a retry would). Still one return.
    workflow.execute({"action_id": first["request_id"]},
                     type("R", (), {"context": workflow.Ctx(ctx.db)})())  # fmt: skip
    assert ctx.db.returns.count_documents({"order_id": "ORD-1026"}) == 1


def test_execute_refuses_an_action_that_is_not_approved(ctx):
    verify(ctx, "98004 10548", "ORD-1026")
    r, _ = tools.execute(ctx, "request_return", {"order_id": "ORD-1026", **RETURN_ARGS})
    workflow.execute({"action_id": r["request_id"]},
                     type("R", (), {"context": workflow.Ctx(ctx.db)})())  # fmt: skip
    assert workflow.get_action(ctx.db, r["request_id"])["status"] == "blocked"
    assert ctx.db.returns.count_documents({"order_id": "ORD-1026"}) == 0


# ---------------------------------------------------------------- durable pause and resume


def test_paused_return_resumes_with_a_fresh_graph(ctx):
    """Nothing about the pause lives in memory: a new graph and saver pick it up."""
    verify(ctx, "98004 10548", "ORD-1026")
    r, _ = tools.execute(ctx, "request_return", {"order_id": "ORD-1026", **RETURN_ARGS})
    assert workflow.is_paused(ctx.db, r["request_id"])
    assert ctx.db.workflow_checkpoints.count_documents({"thread_id": r["request_id"]}) > 0
    done = workflow.decide_action(ctx.db, r["request_id"], approved=True, by="seller")
    assert done["status"] == "executed" and done["result"]["return_id"]
    assert not workflow.is_paused(ctx.db, r["request_id"])


# ---------------------------------------------------------------- store updates reach the chat


def test_seller_decision_reaches_the_model_as_a_system_message(mongo_db, monkeypatch):
    fake = ScriptedClaude([
        ([tool_use("a", "verify_customer", phone="98004 10548", order_id="ORD-1026")], "tool_use"),
        ([tool_use("b", "request_return", order_id="ORD-1026", **RETURN_ARGS)], "tool_use"),
        ([text("Submitted; the store will review it.")], "end_turn"),
        ([text("Good news: it's approved, pickup is booked.")], "end_turn"),
        ([text("Anything else?")], "end_turn"),
    ])  # fmt: skip
    monkeypatch.setattr(chat, "open_stream", fake)
    first = chat.run_turn(mongo_db, "Return ORD-1026 please, too big. 98004 10548")
    cid = first["conversation_id"]
    action = mongo_db.pending_actions.find_one({"order_id": "ORD-1026"})
    workflow.decide_action(mongo_db, action["action_id"], approved=True, by="seller")

    chat.run_turn(mongo_db, "any update?", cid)
    sent = fake.calls[3]["messages"]
    assert sent[-2] == {"role": "user", "content": "any update?"}
    assert sent[-1]["role"] == "system" and "approved by the seller" in sent[-1]["content"]

    chat.run_turn(mongo_db, "thanks", cid)
    again = fake.calls[4]["messages"]
    assert again[: len(sent)] == sent  # append-only: the update is replayed, never edited
    assert sum(m["role"] == "system" for m in again) == 1  # and delivered only once


# ---------------------------------------------------------------- handoff


GOOD_CARD = {
    "reason": "shopper_asked",
    "customer_intent": "Wants a person about refund for ORD-1016",
    "summary": "Shopper wants to return ORD-1016, delivered 9 days ago; window is 7 days. "
    "Asked for a human.",
    "tried": "Verified; checked eligibility (window ended 29 Dec).",
    "suggested_next": "Decide whether to make a goodwill exception.",
}


def test_handoff_stops_the_bot(mongo_db, monkeypatch):
    fake = ScriptedClaude([
        ([tool_use("h", "handoff_to_human", **GOOD_CARD)], "tool_use"),
        ([text("A member of our team will reply here.")], "end_turn"),
    ])  # fmt: skip
    monkeypatch.setattr(chat, "open_stream", fake)
    first = chat.run_turn(mongo_db, "I want a real person")
    assert first["handoff"] and len(fake.calls) == 2
    card = handoff.active(mongo_db, first["conversation_id"])
    assert card["by"] == "model" and card["card_words"] <= handoff.MAX_CARD_WORDS

    second = chat.run_turn(mongo_db, "hello??", first["conversation_id"])
    assert second["with_human"] and len(fake.calls) == 2  # no model call while a human has it

    # The human replies and hands back; the bot then sees what happened.
    conv = mongo_db.conversations.find_one({"conversation_id": first["conversation_id"]})
    from store import chats

    chats.append_thread(mongo_db, conv, "agent", "We'll make an exception: return approved.")
    handoff.resolve(mongo_db, card["handoff_id"])
    fake.script.append(([text("Glad that's sorted!")], "end_turn"))
    chat.run_turn(mongo_db, "thank you", first["conversation_id"])
    note = fake.calls[-1]["messages"][-1]
    assert note["role"] == "system" and "We'll make an exception" in note["content"]
    assert "shopper: hello??" in note["content"]


def test_long_cards_are_sent_back_to_the_model(ctx):
    long_card = GOOD_CARD | {"summary": "word " * 70}
    r, is_error = tools.execute(ctx, "handoff_to_human", long_card)
    assert is_error and r["error"] == "card_too_long"
    assert handoff.active(ctx.db, "conv_test") is None


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("I'll take you to consumer court", "legal_or_safety"),
        ("Filing an FIR now", "legal_or_safety"),
    ],
)
def test_legal_words_always_get_a_human(mongo_db, monkeypatch, message, reason):
    monkeypatch.setattr(chat, "open_stream", ScriptedClaude([([text("I'm sorry.")], "end_turn")]))
    r = chat.run_turn(mongo_db, message)
    card = handoff.active(mongo_db, r["conversation_id"])
    assert card["reason"] == reason and card["by"] == f"system:{reason}"
    assert card["card_words"] <= handoff.MAX_CARD_WORDS and card["suggested_next"]


def test_locked_verification_hands_off(mongo_db, monkeypatch):
    bad = [tool_use(f"v{i}", "verify_customer", phone="99999 00000", order_id="ORD-1012")
           for i in range(3)]  # fmt: skip
    monkeypatch.setattr(chat, "open_stream", ScriptedClaude([
        ([bad[0]], "tool_use"), ([bad[1]], "tool_use"), ([bad[2]], "tool_use"),
        ([text("A support agent will help you.")], "end_turn"),
    ]))  # fmt: skip
    r = chat.run_turn(mongo_db, "ORD-1012 status, 99999 00000")
    card = handoff.active(mongo_db, r["conversation_id"])
    assert card["reason"] == "verification_failed"
    assert card["card_words"] <= handoff.MAX_CARD_WORDS


# ---------------------------------------------------------------- API


def test_inbox_api(api_db):
    client = TestClient(app)
    c = tools.ToolContext(db=api_db, seller_id=SELLER)
    verify(c, "98004 10548", "ORD-1026")
    r, _ = tools.execute(c, "request_return", {"order_id": "ORD-1026", **RETURN_ARGS})
    inbox = client.get("/api/actions?status=pending_approval").json()
    assert [a["action_id"] for a in inbox] == [r["request_id"]] and inbox[0]["paused_in_workflow"]
    ok = client.post(f"/api/actions/{r['request_id']}/decide", json={"approved": True})
    assert ok.json()["status"] == "executed"
    twice = client.post(f"/api/actions/{r['request_id']}/decide", json={"approved": True})
    assert twice.status_code == 409
    bad = client.put(
        f"/api/sellers/{SELLER}/rules", json={"approval_rules": [{"action": "refund_all"}]}
    )
    assert bad.status_code == 400


def test_blockers_are_reported_before_asking_for_the_reason():
    """Eval bug (Phase 5): requiring reason_type made the bot ask 'why?' about an order
    that could not be returned anyway. Blockers now come first; details only if needed."""
    closed = returns.check_return(facts(delivered_on="2026-12-22"), None, None, 0, RULES, TODAY)
    assert closed["eligible"] is False and "29 Dec 2026" in closed["reasons"][0]
    dup = facts(existing_return={"return_id": "RET-001", "status": "pending_approval"})
    assert returns.check_return(dup, None, None, 0, RULES, TODAY)["eligible"] is False
    open_ = returns.check_return(facts(category="innerwear"), None, None, 0, RULES, TODAY)
    assert open_["eligible"] is None and open_["needs"] == ["reason_type", "resolution"]
    assert any("hygiene" in n for n in open_["rules_that_apply"])

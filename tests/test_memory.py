"""Phase 7: memory. Compaction, customer profiles, seller insights, delete-my-data.

Exit criteria tested here (the live 60-turn run is evals/long_chat.py):
  1. A long conversation stays bounded and keeps the order in question.
  2. A returning shopper's memory reaches only that shopper, after verification.
  3. Deleting a customer removes their profile, messages and question embeddings.
"""

import pytest

from agent import chat, memory, tools
from tests.test_loop import ScriptedClaude, text, tool_use

SELLER = "desi-threads"
PRIYA = ("98001 10137", "ORD-1012")
ASIF = ("98004 10548", "ORD-1026")


@pytest.fixture(autouse=True)
def fake_small_model(monkeypatch):
    """The small model (summaries, profiles, FAQ names) is faked: no network in tests."""
    calls = {"summarize": [], "profile": []}

    def summarize(transcript):
        calls["summarize"].append(transcript)
        return {"summary": "Priya is verified. ORD-1012 is out for delivery with Ekart.",
                "current_order_id": "ORD-1012"}, 0.0001  # fmt: skip

    def extract(transcript):
        calls["profile"].append(transcript)
        return {"language": "hinglish", "issue": "Bedsheet too big, asked to return it",
                "resolved": False, "sentiment": "frustrated"}, 0.0001  # fmt: skip

    monkeypatch.setattr(memory, "summarize", summarize)
    monkeypatch.setattr(memory, "extract_profile", extract)
    monkeypatch.setattr(memory, "name_cluster", lambda qs: "Do you ship outside India?")
    return calls


def verify_script(phone, order_id, reply="You're verified."):
    return [
        ([tool_use("v", "verify_customer", phone=phone, order_id=order_id)], "tool_use"),
        ([text(reply)], "end_turn"),
    ]


# ---------------------------------------------------------------- 1. compaction


def test_long_chat_is_compacted_and_keeps_the_order(mongo_db, monkeypatch, fake_small_model):
    monkeypatch.setenv("MEMORY_COMPACT_TURNS", "5")
    fake = ScriptedClaude([*verify_script(*PRIYA), ([text("Sure, anything else?")], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    cid = chat.run_turn(mongo_db, "ORD-1012, phone 98001 10137")["conversation_id"]
    sizes, compacted_at = [], []
    for i in range(59):  # 60 turns in total
        events = list(chat.stream_reply(mongo_db, f"question {i}", cid))
        sizes.append(len(fake.calls[-1]["messages"]))
        if any(e["type"] == "compacted" for e in events):
            compacted_at.append(i + 2)  # the turn number that started a new context
    assert compacted_at[:3] == [6, 11, 16]  # every 5 turns
    conv = mongo_db.conversations.find_one({"conversation_id": cid})
    assert conv["compactions"] == 11 and conv["epoch"] == 11
    assert max(sizes) <= 2 * 5 + 2  # bounded: never more than one context's worth
    first = fake.calls[-1]["messages"][0]
    assert first["role"] == "user" and "ORD-1012" in first["content"][0]["text"]
    assert conv["verified_customer_id"] == "CUST-001"  # verification survives compaction
    # Nothing from an old context is replayed (no thinking blocks carried over).
    assert all(isinstance(m["content"], (str, list)) for m in fake.calls[-1]["messages"])


def test_within_a_context_history_only_grows(mongo_db, monkeypatch):
    monkeypatch.setenv("MEMORY_COMPACT_TURNS", "3")
    fake = ScriptedClaude([([text("ok")], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    cid = chat.run_turn(mongo_db, "hi")["conversation_id"]
    for i in range(5):
        chat.run_turn(mongo_db, f"m{i}", cid)
    # calls: 0..2 epoch 0, compaction before call 3, calls 3..5 epoch 1
    a, b = fake.calls[3]["messages"], fake.calls[4]["messages"]
    assert b[: len(a)] == a  # append-only inside the new context
    assert a[0]["content"][0]["text"].startswith("Summary of this chat so far")
    assert a[0]["content"][1] == {"type": "text", "text": "m2"}


# ---------------------------------------------------------------- 2. profiles


def chat_as(mongo_db, monkeypatch, who, message="hi"):
    fake = ScriptedClaude(verify_script(*who))
    monkeypatch.setattr(chat, "open_stream", fake)
    result = chat.run_turn(mongo_db, message)
    tool_result = next(
        block
        for m in fake.calls[1]["messages"]
        if isinstance(m["content"], list)
        for block in m["content"]
        if block.get("type") == "tool_result"
    )
    return result["conversation_id"], tool_result["content"]


def test_returning_customer_is_remembered_only_after_verifying(mongo_db, monkeypatch):
    first, _ = chat_as(mongo_db, monkeypatch, ASIF, "my bedsheet is too big")
    assert memory.update_profile(mongo_db, first)["language"] == "hinglish"

    _, seen = chat_as(mongo_db, monkeypatch, ASIF, "hello again")
    assert "returning_customer" in seen and "Bedsheet too big" in seen
    assert '"orders_discussed_before": ["ORD-1026"]' in seen

    _, other = chat_as(mongo_db, monkeypatch, PRIYA, "hello")
    assert "returning_customer" not in other and "Bedsheet" not in other  # never another's


def test_unverified_chats_build_no_profile(mongo_db, monkeypatch, fake_small_model):
    fake = ScriptedClaude([([text("Please share your phone and order ID.")], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    cid = chat.run_turn(mongo_db, "I'm Asif, what was my last issue?")["conversation_id"]
    assert memory.update_profile(mongo_db, cid) is None
    assert fake_small_model["profile"] == [] and mongo_db.customer_profiles.count_documents({}) == 0


def test_profiles_are_per_seller(mongo_db, monkeypatch):
    cid, _ = chat_as(mongo_db, monkeypatch, ASIF)
    memory.update_profile(mongo_db, cid)
    assert memory.profile_brief(mongo_db, "other-seller", "CUST-004") is None


def test_open_requests_come_from_live_data(mongo_db):
    mongo_db.pending_actions.insert_one({"action_id": "RET-1", "seller_id": SELLER,
        "customer_id": "CUST-004", "order_id": "ORD-1026", "type": "return",
        "status": "pending_approval"})  # fmt: skip
    brief = memory.profile_brief(mongo_db, SELLER, "CUST-004")
    assert brief["open_requests"][0]["request_id"] == "RET-1"


def test_profile_job_picks_quiet_chats_once(mongo_db, monkeypatch, fake_small_model):
    cid, _ = chat_as(mongo_db, monkeypatch, ASIF)
    assert memory.run_profile_job(mongo_db, idle_minutes=-1) == 1
    assert memory.run_profile_job(mongo_db, idle_minutes=-1) == 0  # already up to date
    assert len(fake_small_model["profile"]) == 1


# ---------------------------------------------------------------- 3. seller insights


@pytest.fixture
def fake_embeddings(monkeypatch):
    from rag import embeddings
    from tests.test_rag import fake_embed

    monkeypatch.setattr(embeddings, "embed", fake_embed)


def test_unanswered_questions_become_faq_suggestions(mongo_db, monkeypatch, fake_embeddings):
    conv = {"conversation_id": "c1", "seller_id": SELLER, "verified_customer_id": None}
    for q in ["do you ship to nepal", "can you ship to nepal please", "nepal ship possible?"]:
        memory.log_policy_gap(mongo_db, conv, q, "I'm not sure, let me connect you to our team.",
                              ["search_policies"])  # fmt: skip
    memory.log_policy_gap(mongo_db, conv, "where is my order", "It's on the way.", ["get_order"])
    assert mongo_db.policy_gaps.count_documents({}) == 3  # answered questions aren't gaps

    made = memory.run_insights(mongo_db, SELLER, threshold=0.3)
    assert len(made) == 1 and made[0]["count"] == 3
    out = memory.decide_faq(mongo_db, made[0]["suggestion_id"], "We ship within India only.",
                            approve=True)  # fmt: skip
    assert out["document"]["doc_id"] == "faq"
    from rag.store import search

    hits = search(mongo_db, SELLER, "ship to nepal", k=3, mode="keyword")
    assert any("within India only" in h["text"] for h in hits)


def test_an_faq_needs_the_sellers_answer(mongo_db, fake_embeddings):
    conv = {"conversation_id": "c1", "seller_id": SELLER}
    for q in ["gift wrap?", "do you gift wrap"]:
        memory.log_policy_gap(mongo_db, conv, q, "not sure", ["search_policies"])
    made = memory.run_insights(mongo_db, SELLER, threshold=0.1)
    with pytest.raises(ValueError):
        memory.decide_faq(mongo_db, made[0]["suggestion_id"], "", approve=True)


# ---------------------------------------------------------------- 4. delete my data


def test_delete_removes_everything_about_one_customer(mongo_db, monkeypatch, fake_embeddings):
    asif_chat, _ = chat_as(mongo_db, monkeypatch, ASIF, "bedsheet too big")
    memory.update_profile(mongo_db, asif_chat)
    priya_chat, _ = chat_as(mongo_db, monkeypatch, PRIYA)
    # an unverified chat where Asif typed his number
    fake = ScriptedClaude([([text("Thanks, and the order ID?")], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    loose = chat.run_turn(mongo_db, "my number is 98004-10548")["conversation_id"]
    conv = mongo_db.conversations.find_one({"conversation_id": asif_chat})
    for q in ["do you ship to nepal", "nepal shipping?"]:
        memory.log_policy_gap(mongo_db, conv, q, "not sure", ["search_policies"])
    memory.run_insights(mongo_db, SELLER, threshold=0.3)
    mongo_db.pending_actions.insert_one({"action_id": "RET-9", "seller_id": SELLER,
        "customer_id": "CUST-004", "order_id": "ORD-1026", "type": "return",
        "status": "pending_approval"})  # fmt: skip
    mongo_db.workflow_checkpoints.insert_one({"thread_id": "RET-9"})

    receipt = memory.delete_customer_data(mongo_db, SELLER, "CUST-004", phone="98004 10548")

    for cid in (asif_chat, loose):
        assert mongo_db.messages.count_documents({"conversation_id": cid}) == 0
        assert mongo_db.traces.count_documents({"conversation_id": cid}) == 0
        assert mongo_db.conversations.count_documents({"conversation_id": cid}) == 0
    assert mongo_db.customer_profiles.count_documents({"customer_id": "CUST-004"}) == 0
    assert mongo_db.policy_gaps.count_documents({}) == 0  # question embeddings gone
    assert mongo_db.faq_suggestions.count_documents({}) == 0  # only Asif asked: removed
    assert mongo_db.pending_actions.count_documents({"customer_id": "CUST-004"}) == 0
    assert mongo_db.workflow_checkpoints.count_documents({"thread_id": "RET-9"}) == 0
    assert mongo_db.messages.count_documents({"conversation_id": priya_chat}) > 0  # others stay
    assert receipt["counts"]["profile"] == 1 and "CUST-004" not in str(receipt)
    assert mongo_db.deletion_log.count_documents({}) == 1


def test_delete_api(api_db, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    r = TestClient(app).post(f"/api/sellers/{SELLER}/customers/CUST-004/delete", json={})
    assert r.status_code == 200 and r.json()["counts"]["profile"] == 0


def test_tools_still_hide_the_profile_before_verification(mongo_db):
    ctx = tools.ToolContext(db=mongo_db, seller_id=SELLER)
    mongo_db.customer_profiles.insert_one({"seller_id": SELLER, "customer_id": "CUST-004",
                                           "history": [], "language": "english"})  # fmt: skip
    wrong = tools.verify_customer(ctx, "98004 10548", "ORD-1012")  # not his order
    assert not wrong["verified"] and "returning_customer" not in wrong

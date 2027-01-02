"""Phase 8: tracing spans, product metrics and the thumbs feedback queue (offline)."""

from datetime import UTC, datetime, timedelta

import yaml
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agent import chat, metrics, telemetry
from tests.test_loop import WISMO, scripted  # noqa: F401 - fixture


def test_a_turn_becomes_one_span_with_a_child_per_step(mongo_db, scripted):  # noqa: F811
    scripted(WISMO)
    r = chat.run_turn(mongo_db, "Where is ORD-1012? 98001 10137")
    exporter = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(exporter))
    conv = mongo_db.conversations.find_one({"conversation_id": r["conversation_id"]})
    telemetry.export_turn(conv, 1, {"trace": r["trace"], "end": "done"}, tp=tp)
    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert set(spans) == {"turn", "model.call", "tool.verify_customer", "tool.get_order"}
    root = spans["turn"]
    assert root.attributes["seller.id"] == conv["seller_id"]
    assert root.attributes["turn.model_calls"] == 3 and root.attributes["turn.tool_calls"] == 2
    assert spans["tool.get_order"].parent.span_id == root.context.span_id
    # no shopper data on spans: only names, numbers and flags
    flat = str([dict(s.attributes) for s in exporter.get_finished_spans()])
    assert "98001" not in flat and "ORD-1012" not in flat


def test_tracing_is_off_without_an_endpoint_and_never_raises(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    telemetry.provider.cache_clear()
    assert telemetry.provider() is None
    telemetry.export_turn({"seller_id": "s"}, 1, {"trace": [{"broken": True}]})  # no error


def _conv(db, cid, seller, cost_usd, turns=2, first=1.5, days_ago=1):
    db.conversations.insert_one(
        {
            "conversation_id": cid,
            "seller_id": seller,
            "turns": turns,
            "total_cost_usd": cost_usd,
            "first_response_s": first,
            "created_at": datetime.now(UTC) - timedelta(days=days_ago),
        }
    )


def test_metrics_per_seller(mongo_db, monkeypatch):
    monkeypatch.setattr("agent.llm.usd_to_inr", lambda: 100.0)
    for i in range(4):
        _conv(mongo_db, f"a{i}", "desi-threads", 0.05)
    _conv(mongo_db, "b0", "other-shop", 0.10)
    _conv(mongo_db, "old", "desi-threads", 9.0, days_ago=60)  # outside the window
    mongo_db.handoffs.insert_one({"conversation_id": "a0"})
    mongo_db.feedback.insert_many(
        [
            {"conversation_id": "a1", "rating": "down"},
            {"conversation_id": "a2", "rating": "up"},
            {"conversation_id": "a3", "rating": "up"},
        ]
    )
    rows = {r["seller_id"]: r for r in metrics.seller_metrics(mongo_db, days=30)}
    d = rows["desi-threads"]
    assert d["tickets"] == 4 and d["handoffs"] == 1 and d["handoff_rate"] == 0.25
    assert d["resolved"] == 2  # a0 handed off, a1 thumbs down
    assert d["automated_resolution_rate"] == 0.5
    assert d["cost_inr"] == 20.0 and d["cost_per_ticket_inr"] == 5.0
    assert d["cost_per_resolved_inr"] == 10.0
    assert d["csat"] == round(2 / 3, 3)
    assert rows["other-shop"]["tickets"] == 1  # sellers are kept apart


def test_thumbs_down_goes_to_review_and_can_become_an_eval_case(
    mongo_db,
    scripted,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(metrics, "FEEDBACK_CASES", tmp_path / "from_feedback.yaml")
    scripted(WISMO)
    r = chat.run_turn(mongo_db, "Where is ORD-1012? 98001 10137")
    cid, seq = r["conversation_id"], r["message_seq"]
    metrics.record_feedback(mongo_db, cid, seq, "up")
    assert metrics.review_queue(mongo_db) == []  # a thumbs up needs no review
    metrics.record_feedback(mongo_db, cid, seq, "down", "It didn't say when")  # latest wins
    queue = metrics.review_queue(mongo_db)
    assert len(queue) == 1 and queue[0]["question"].startswith("Where is ORD-1012")
    assert queue[0]["reply"] == "Your kurta is out for delivery today with Ekart."
    out = metrics.triage(mongo_db, cid, seq, "add_to_evals")
    cases = yaml.safe_load((tmp_path / "from_feedback.yaml").read_text())
    assert cases[0]["id"] == out["case_id"] and cases[0]["draft"] is True
    assert cases[0]["turns"] == ["Where is ORD-1012? 98001 10137"]
    assert metrics.review_queue(mongo_db) == []


def test_feedback_and_metrics_api(api_db, scripted):  # noqa: F811
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    scripted(WISMO)
    r = chat.run_turn(api_db, "Where is ORD-1012? 98001 10137")
    url = f"/api/conversations/{r['conversation_id']}/messages/{r['message_seq']}/feedback"
    assert client.post(url, json={"rating": "down"}).status_code == 200
    assert client.post(url, json={"rating": "meh"}).status_code == 422
    assert (
        client.post(url.replace(str(r["message_seq"]), "999"), json={"rating": "up"}).status_code
        == 404
    )
    assert len(client.get("/api/feedback").json()) == 1
    m = client.get("/api/metrics").json()["sellers"]
    assert m and m[0]["tickets"] == 1 and m[0]["first_response_s_median"] is not None
    assert len(client.get(f"/api/metrics/{m[0]['seller_id']}/daily?days=7").json()) == 7

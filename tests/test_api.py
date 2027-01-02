from fastapi.testclient import TestClient

from agent import llm
from app.main import app

client = TestClient(app)


def test_health():
    assert client.get("/health").json() == {"status": "ok"}


def test_console_page_is_served():
    response = client.get("/console")
    assert response.status_code == 200
    assert "Support Agent Console" in response.text


def test_root_redirects_to_console():
    assert client.get("/", follow_redirects=False).headers["location"] == "/console"


def test_get_order_by_id(api_db):
    body = client.get("/orders/ORD-1012").json()
    assert body["order_id"] == "ORD-1012"
    assert body["payment_mode"] in ("prepaid", "cod")
    assert body["customer"]["name"]
    assert body["returns"] == []


def test_order_detail_includes_its_returns(api_db):
    assert client.get("/api/orders/ORD-1001").json()["returns"][0]["return_id"] == "RET-001"


def test_unknown_order_is_404(api_db):
    assert client.get("/orders/ORD-9999").status_code == 404


def test_list_orders_filters(api_db):
    assert len(client.get("/api/orders").json()) == 50
    cod = client.get("/api/orders", params={"payment_mode": "cod"}).json()
    assert cod and all(o["payment_mode"] == "cod" for o in cod)
    priya = client.get("/api/orders", params={"search": "priya"}).json()
    assert priya and all(o["customer_name"] == "Priya Sharma" for o in priya)


def test_search_with_regex_characters_does_not_crash(api_db):
    assert client.get("/api/orders", params={"search": "ORD-(1"}).status_code == 200


def test_summary_counts_scenarios(api_db):
    s = client.get("/api/summary").json()
    assert s["orders"] == 50 and s["late_shipments"] >= 1 and s["returns"] == 3


def test_customer_by_phone(api_db):
    body = client.get("/api/customers/by-phone", params={"phone": "09800110137"}).json()
    assert body["name"] == "Priya Sharma" and len(body["orders"]) >= 3


def test_reseed_restores_50_orders(api_db):
    api_db.orders.delete_many({"status": "cancelled"})
    assert client.post("/api/seed").json() == {"ok": True, "orders": 50}


def test_status_reports_memory_store_and_never_leaks_key(monkeypatch):
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-value")
    response = client.get("/api/status")
    body = response.json()
    assert body["store"]["ok"] and body["store"]["orders"] == 50
    assert body["llm"]["key_set"] is True
    assert "sk-secret-value" not in response.text


def test_ask_returns_answer_and_metrics(monkeypatch):
    fake = llm.AskResult(
        "Namaste!", "claude-opus-5-5", "low", "end_turn", 150, 200, 0.0046, 0.39, 3.1, "call-123"
    )
    monkeypatch.setattr(llm, "ask", lambda question, effort: fake)
    body = client.post("/api/ask", json={"question": "hi", "effort": "low"}).json()
    assert body["answer"] == "Namaste!" and body["cost_inr"] == 0.39


def test_ask_rejects_bad_effort_and_empty_question():
    assert client.post("/api/ask", json={"question": "hi", "effort": "turbo"}).status_code == 422
    assert client.post("/api/ask", json={"question": ""}).status_code == 422


def test_ask_shows_llm_errors_as_502(monkeypatch):
    def boom(question, effort):
        raise llm.LLMError("Authentication failed: check ANTHROPIC_API_KEY in .env")

    monkeypatch.setattr(llm, "ask", boom)
    response = client.post("/api/ask", json={"question": "hi"})
    assert response.status_code == 502 and "Authentication" in response.json()["detail"]


def test_connectors_show_discovered_tools_and_no_secrets(api_db):
    r = client.get("/api/connectors").json()
    assert r["platform"] == "fake" and r["error"] is None
    names = {t["name"]: t for t in r["tools"]}
    visible = {n for n, t in names.items() if t["model_sees"] is not None}
    assert visible == {
        "verify_customer",
        "list_orders",
        "get_order",
        "get_tracking",
        "search_policies",
        "check_return_eligibility",
        "request_return",
        "request_cancellation",
        "get_request_status",
        "handoff_to_human",
    }
    # Phase 5: internal and write tools are discovered but never shown to the model
    hidden = {n for n, t in names.items() if t["model_sees"] is None}
    assert hidden == {"get_order_facts", "list_returns", "create_return", "cancel_order"}
    assert names["create_return"]["policy"]["write"] is True
    assert names["get_order"]["model_sees"] == ["order_id"]  # customer_id hidden
    assert names["get_order"]["policy"]["host_args"] == ["customer_id"]


def test_health_and_readiness(api_db):
    assert client.get("/healthz").json() == {"ok": True}
    assert client.get("/readyz").status_code == 200

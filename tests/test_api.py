from fastapi.testclient import TestClient

from app.main import app


def test_health(store_path):
    assert TestClient(app).get("/health").json() == {"status": "ok"}


def test_get_order_by_id(store_path):
    response = TestClient(app).get("/orders/ORD-1012")
    assert response.status_code == 200
    body = response.json()
    assert body["order_id"] == "ORD-1012"
    assert body["payment_mode"] in ("prepaid", "cod")


def test_unknown_order_is_404(store_path):
    assert TestClient(app).get("/orders/ORD-9999").status_code == 404

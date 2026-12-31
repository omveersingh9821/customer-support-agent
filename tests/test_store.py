"""The fake store must hold the scenarios later phases depend on."""

from datetime import date

from store import db
from store.seed import STATUS_PLAN, TODAY, seed


def test_seeds_exactly_50_orders(conn):
    assert conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 50


def test_every_status_and_payment_mode_is_present(conn):
    statuses = {r[0] for r in conn.execute("SELECT DISTINCT status FROM orders")}
    modes = {r[0] for r in conn.execute("SELECT DISTINCT payment_mode FROM orders")}
    assert statuses == set(STATUS_PLAN)
    assert modes == {"prepaid", "cod"}


def test_returns_any_order_by_id(conn):
    for (order_id,) in conn.execute("SELECT order_id FROM orders").fetchall():
        order = db.get_order(conn, order_id)
        assert order is not None and order["order_id"] == order_id


def test_order_lookup_tolerates_customer_typing(conn):
    assert db.get_order(conn, "  ord-1012 ")["order_id"] == "ORD-1012"


def test_unknown_order_returns_none(conn):
    assert db.get_order(conn, "ORD-9999") is None


def test_shipped_orders_have_tracking_and_placed_orders_do_not(conn):
    for order_id, status in conn.execute("SELECT order_id, status FROM orders").fetchall():
        order = db.get_order(conn, order_id)
        if status in ("placed", "cancelled"):
            assert order["awb"] is None
        else:
            assert order["awb"] is not None


def test_has_late_shipments(conn):
    late = conn.execute(
        "SELECT count(*) FROM shipments WHERE status = 'in_transit' AND eta < ?",
        (TODAY.isoformat(),),
    ).fetchone()[0]
    assert late >= 1


def test_has_deliveries_inside_and_outside_return_window(conn):
    rows = conn.execute("SELECT delivered_at FROM orders WHERE status = 'delivered'").fetchall()
    ages = [(TODAY - date.fromisoformat(d)).days for (d,) in rows]
    assert any(a <= 7 for a in ages) and any(a > 7 for a in ages)


def test_some_customers_have_several_orders(conn):
    top = conn.execute(
        "SELECT count(*) c FROM orders GROUP BY customer_id ORDER BY c DESC LIMIT 1"
    ).fetchone()[0]
    assert top >= 3


def test_find_customer_by_phone_ignores_formatting(conn):
    phone = conn.execute("SELECT phone FROM customers LIMIT 1").fetchone()[0]
    messy = phone.replace("+91 ", "0").replace(" ", "-")
    assert db.find_customer_by_phone(conn, messy)["phone"] == phone


def test_seed_is_deterministic(tmp_path):
    dumps = []
    for name in ("a.db", "b.db"):
        path = str(tmp_path / name)
        seed(path)
        c = db.connect(path)
        dumps.append(list(c.iterdump()))
        c.close()
    assert dumps[0] == dumps[1]

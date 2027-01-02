"""The fake store must hold the scenarios later phases depend on."""

from datetime import timedelta

from store import db
from store.seed import STATUS_PLAN, TODAY, as_dt, build_documents

NOW = as_dt(TODAY)


def test_seeds_exactly_50_orders(mongo_db):
    assert mongo_db.orders.count_documents({}) == 50


def test_every_status_and_payment_mode_is_present(mongo_db):
    assert set(mongo_db.orders.distinct("status")) == set(STATUS_PLAN)
    assert set(mongo_db.orders.distinct("payment_mode")) == {"prepaid", "cod"}


def test_returns_any_order_by_id(mongo_db):
    for order_id in mongo_db.orders.distinct("order_id"):
        order = db.get_order(mongo_db, order_id, "desi-threads")
        assert order["order_id"] == order_id
        assert order["customer"]["name"]


def test_results_never_leak_mongo_ids(mongo_db):
    order = db.get_order(mongo_db, "ORD-1012", "desi-threads")
    assert "_id" not in order and "_id" not in order["customer"]


def test_order_lookup_tolerates_customer_typing(mongo_db):
    assert db.get_order(mongo_db, "  ord-1012 ", "desi-threads")["order_id"] == "ORD-1012"


def test_unknown_order_returns_none(mongo_db):
    assert db.get_order(mongo_db, "ORD-9999", "desi-threads") is None


def test_only_shipped_orders_have_an_embedded_shipment(mongo_db):
    for order in mongo_db.orders.find():
        if order["status"] in ("placed", "cancelled"):
            assert order["shipment"] is None
        else:
            assert order["shipment"]["awb"]


def test_has_late_shipments(mongo_db):
    late = mongo_db.orders.count_documents(
        {"shipment.status": "in_transit", "shipment.eta": {"$lt": NOW}}
    )
    assert late >= 1


def test_has_deliveries_inside_and_outside_return_window(mongo_db):
    window_start = NOW - timedelta(days=7)
    inside = mongo_db.orders.count_documents({"delivered_at": {"$gte": window_start}})
    outside = mongo_db.orders.count_documents({"delivered_at": {"$lt": window_start}})
    assert inside >= 1 and outside >= 1


def test_some_customers_have_several_orders(mongo_db):
    top = next(
        mongo_db.orders.aggregate(
            [
                {"$group": {"_id": "$customer_id", "orders": {"$sum": 1}}},
                {"$sort": {"orders": -1}},
                {"$limit": 1},
            ]
        )
    )
    assert top["orders"] >= 3


def test_list_orders_for_customer_is_newest_first(mongo_db):
    orders = db.list_orders_for_customer(mongo_db, "CUST-001", "desi-threads")
    dates = [o["created_at"] for o in orders]
    assert len(orders) >= 3 and dates == sorted(dates, reverse=True)


def test_find_customer_by_phone_ignores_formatting(mongo_db):
    phone = mongo_db.customers.find_one()["phone"]
    messy = phone.replace("+91 ", "0").replace(" ", "-")
    assert db.find_customer_by_phone(mongo_db, messy, "desi-threads")["phone"] == phone


def test_every_document_carries_seller_id():
    for docs in build_documents().values():
        assert all(d["seller_id"] == "desi-threads" for d in docs)


def test_seed_is_deterministic():
    assert build_documents() == build_documents()

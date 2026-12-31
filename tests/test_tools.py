"""Phase 2 tools: verification is enforced in code, results are small, errors are data."""

import pytest

from agent import tools


@pytest.fixture
def ctx(mongo_db):
    return tools.ToolContext(db=mongo_db, seller_id="desi-threads")


def verified(ctx, phone="98001 10137", order_id="ORD-1012"):
    assert tools.verify_customer(ctx, phone, order_id=order_id)["verified"] is True
    return ctx


def test_lookups_refuse_before_verification(ctx):
    for name, args in [
        ("list_orders", {}),
        ("get_order", {"order_id": "ORD-1012"}),
        ("get_tracking", {"awb": "EK1405126228"}),
    ]:
        result, is_error = tools.execute(ctx, name, args)
        assert result["error"] == "not_verified" and is_error
        assert "Kurta" not in str(result)


def test_verify_with_any_phone_format_or_email(ctx):
    assert tools.verify_customer(ctx, "+91-98001-10137", order_id="ord-1012")["verified"]
    other = tools.ToolContext(db=ctx.db, seller_id="desi-threads")
    result = tools.verify_customer(other, "09800110137", email="Priya.Sharma@example.com")
    assert result == {
        "verified": True,
        "first_name": "Priya",
        "city": "Jaipur",
        "orders_on_file": 5,
    }


def test_wrong_details_do_not_say_which_part_was_wrong(ctx):
    result = tools.verify_customer(ctx, "99999 00000", order_id="ORD-1012")
    assert result["verified"] is False and result["attempts_left"] == 2
    assert "phone" not in result["message"].lower() and ctx.verified_customer_id is None


def test_real_phone_with_someone_elses_order_fails(ctx):
    # Rahul's real phone + Priya's order ID must not verify.
    assert tools.verify_customer(ctx, "98002 10274", order_id="ORD-1012")["verified"] is False


def test_locked_after_three_failures_even_with_right_details(ctx):
    for _ in range(3):
        tools.verify_customer(ctx, "99999 00000", order_id="ORD-1012")
    assert tools.verify_customer(ctx, "98001 10137", order_id="ORD-1012")["error"] == "locked"


def test_verification_is_saved_on_the_conversation(mongo_db):
    mongo_db.conversations.insert_one({"conversation_id": "c1", "seller_id": "desi-threads"})
    ctx = tools.ToolContext.for_conversation(
        mongo_db, {"conversation_id": "c1", "seller_id": "desi-threads"}
    )
    verified(ctx)
    again = tools.ToolContext.for_conversation(
        mongo_db, mongo_db.conversations.find_one({"conversation_id": "c1"})
    )
    assert again.verified_customer_id == "CUST-001"


def test_cannot_read_another_customers_order_after_verifying(ctx):
    verified(ctx)  # Priya
    assert tools.get_order(ctx, "ORD-1004")["error"] == "order_not_found"  # Rahul's order
    assert tools.get_tracking(ctx, "EK2137651678")["error"] == "awb_not_found"


def test_get_order_is_trimmed_and_formatted(ctx):
    result = tools.get_order(verified(ctx), "ORD-1012")
    assert result["status"] == "out_for_delivery" and result["courier"] == "Ekart"
    assert result["eta"] == "31 Dec 2026" and result["eta_relative"] == "today"
    assert "customer_id" not in result and "_id" not in result and "delivered_on" not in result


def test_late_shipment_is_flagged(ctx):
    verified(ctx, "98014 11918", "ORD-1013")
    tracking = tools.get_tracking(ctx, "EK1822873088")
    assert tracking["is_late"] is True and tracking["days_late"] == 1
    late = [o for o in tools.list_orders(ctx)["orders"] if o.get("is_late")]
    assert [o["order_id"] for o in late] == ["ORD-1013"]


def test_courier_outage_returns_last_known_status(ctx, monkeypatch):
    monkeypatch.setenv("COURIER_OUTAGE", "Ekart")
    result, is_error = tools.execute(
        verified(ctx, "98002 10274", "ORD-1004"), "get_tracking", {"awb": "EK2137651678"}
    )
    assert result["error"] == "courier_unavailable" and not is_error
    assert result["last_known"]["last_scan_city"] == "Bengaluru"


def test_bad_input_and_unknown_tool_are_errors_not_crashes(ctx):
    result, is_error = tools.execute(ctx, "get_order", {"order": "ORD-1"})
    assert result["error"] == "invalid_input" and is_error
    result, is_error = tools.execute(ctx, "delete_order", {})
    assert result["error"] == "unknown_tool" and is_error


def test_no_tool_lets_the_model_choose_whose_data():
    for definition in tools.definitions():
        assert "customer_id" not in definition["input_schema"]["properties"]
        assert definition["input_schema"]["additionalProperties"] is False

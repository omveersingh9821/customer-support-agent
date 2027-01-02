"""Tools since Phase 4: served over MCP (in process here), with the host policy in front.

Every call goes through tools.execute, exactly like the model's, so these tests cover the
MCP server, the connection, and the security rules in agent/tools.py together.
"""

import pytest

from agent import mcp_host, tools


@pytest.fixture
def ctx(mongo_db):
    return tools.ToolContext(db=mongo_db, seller_id="desi-threads")


def call(ctx, name, **args):
    return tools.execute(ctx, name, args)[0]


def verified(ctx, phone="98001 10137", order_id="ORD-1012"):
    assert tools.verify_customer(ctx, phone, order_id=order_id)["verified"] is True
    return ctx


def test_tools_are_discovered_from_the_mcp_servers(ctx):
    names = [d["name"] for d in tools.definitions(ctx)]
    assert names == [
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
    ]
    servers = {
        t.name: t.conn.role for t in mcp_host.for_seller(ctx.db, "desi-threads").tools.values()
    }
    assert servers == {
        "verify_customer": "store",
        "list_orders": "store",
        "get_order": "store",
        "get_tracking": "courier",
        # Phase 5 internal/write tools: discovered, but never offered to the model
        "get_order_facts": "store",
        "list_returns": "store",
        "create_return": "store",
        "cancel_order": "store",
    }


def test_no_tool_lets_the_model_choose_whose_data(ctx):
    for definition in tools.definitions(ctx):
        assert "customer_id" not in definition["input_schema"]["properties"]
        assert definition["input_schema"]["additionalProperties"] is False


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
    # The server returned customer_id too; the host kept it and hid it from the model.
    assert result == {
        "verified": True,
        "first_name": "Priya",
        "city": "Jaipur",
        "orders_on_file": 5,
    }
    assert other.verified_customer_id == "CUST-001"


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


def test_verification_and_known_awbs_are_saved_on_the_conversation(mongo_db):
    mongo_db.conversations.insert_one({"conversation_id": "c1", "seller_id": "desi-threads"})
    ctx = tools.ToolContext.for_conversation(
        mongo_db, {"conversation_id": "c1", "seller_id": "desi-threads"}
    )
    call(verified(ctx), "get_order", order_id="ORD-1012")
    again = tools.ToolContext.for_conversation(
        mongo_db, mongo_db.conversations.find_one({"conversation_id": "c1"})
    )
    assert again.verified_customer_id == "CUST-001"
    assert again.known["awb"] == ["EK1405126228"]
    assert again.known["order_id"] == ["ORD-1012"]  # Phase 7: orders seen, for the profile


def test_model_cannot_inject_a_customer_id(ctx):
    verified(ctx)  # Priya
    # A prompt-injected call naming Rahul's customer id still reads Priya's data only.
    result = call(ctx, "get_order", order_id="ORD-1004", customer_id="CUST-002")
    assert result["error"] == "order_not_found"
    rows = call(ctx, "list_orders", customer_id="CUST-002")["orders"]
    assert {r["order_id"] for r in rows} >= {"ORD-1012"} and "ORD-1004" not in str(rows)


def test_cannot_track_an_awb_that_never_appeared_for_this_shopper(ctx):
    verified(ctx)  # Priya; EK2137651678 is Rahul's parcel
    result, is_error = tools.execute(ctx, "get_tracking", {"awb": "EK2137651678"})
    assert result["error"] == "awb_not_found" and is_error
    call(ctx, "get_order", order_id="ORD-1012")  # now her AWB is known
    assert call(ctx, "get_tracking", awb="ek1405126228")["status"] == "out_for_delivery"


def test_get_order_is_trimmed_and_formatted(ctx):
    result = call(verified(ctx), "get_order", order_id="ORD-1012")
    assert result["status"] == "out_for_delivery" and result["courier"] == "Ekart"
    assert result["eta"] == "31 Dec 2026" and result["eta_relative"] == "today"
    assert "customer_id" not in result and "_id" not in result and "delivered_on" not in result


def test_late_shipment_is_flagged(ctx):
    verified(ctx, "98014 11918", "ORD-1013")
    call(ctx, "get_order", order_id="ORD-1013")
    tracking = call(ctx, "get_tracking", awb="EK1822873088")
    assert tracking["is_late"] is True and tracking["days_late"] == 1
    late = [o for o in call(ctx, "list_orders")["orders"] if o.get("is_late")]
    assert [o["order_id"] for o in late] == ["ORD-1013"]


def test_courier_outage_returns_last_known_status(ctx, monkeypatch):
    monkeypatch.setenv("COURIER_OUTAGE", "Ekart")
    call(verified(ctx, "98002 10274", "ORD-1004"), "get_order", order_id="ORD-1004")
    result, is_error = tools.execute(ctx, "get_tracking", {"awb": "EK2137651678"})
    assert result["error"] == "courier_unavailable" and not is_error
    assert result["last_known"]["last_scan_city"] == "Bengaluru"


def test_bad_input_and_unknown_tool_are_errors_not_crashes(ctx):
    verified(ctx)
    result, is_error = tools.execute(ctx, "get_order", {"order": "ORD-1"})
    assert result["error"] == "invalid_input" and is_error
    result, is_error = tools.execute(ctx, "delete_order", {})
    assert result["error"] == "unknown_tool" and is_error


def test_unreachable_server_is_an_error_result(ctx, monkeypatch):
    verified(ctx)

    def down(self, name, args):
        raise ConnectionError("store server down")

    monkeypatch.setattr(mcp_host.SellerTools, "call", down)
    result, is_error = tools.execute(ctx, "list_orders", {})
    assert result["error"] == "store_unavailable" and is_error

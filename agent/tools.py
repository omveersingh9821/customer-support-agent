"""The agent's tools: read-only lookups against the fake store and courier.

Four rules this file follows (each one is a Phase 2 lesson):

1. FEW TOOLS, SHARP DESCRIPTIONS. The description tells the model WHEN to call the
   tool, not just what it does. The model only sees name + description + schema.
2. SMALL, MODEL-FRIENDLY RESULTS. We return the 6 to 10 fields a support reply needs,
   with dates already formatted and "late" already computed, not raw documents.
3. ERRORS ARE DATA. A missing order or a courier outage comes back as a normal
   result with `error`, `message` and `next_step`, so the model can recover
   (ask again, give the last known status) instead of crashing the loop.
4. SECURITY IN CODE, NOT IN THE PROMPT. Whether the shopper is verified lives on the
   conversation in the database. The model cannot set it: no tool takes a
   customer_id, and every order lookup checks the order belongs to the verified
   customer. A prompt injection can make the model *ask*; it can't make the code say yes.
"""

import os
from dataclasses import dataclass
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pymongo.database import Database

from store import courier
from store.db import phone_digits

MAX_VERIFY_FAILURES = 3


def store_today() -> date:
    """The fake store's 'today' (the seed's fixed date), so dates and 'late' are stable."""
    raw = os.getenv("STORE_TODAY")
    if raw:
        return date.fromisoformat(raw)
    from store.seed import TODAY

    return TODAY


# ---------------------------------------------------------------- per-conversation state


@dataclass
class ToolContext:
    """What a tool may know about the conversation. Built by our code, never by the model."""

    db: Database
    seller_id: str
    conversation_id: str | None = None
    verified_customer_id: str | None = None
    verify_failures: int = 0

    def _save(self) -> None:
        if self.conversation_id:
            self.db.conversations.update_one(
                {"conversation_id": self.conversation_id},
                {
                    "$set": {
                        "verified_customer_id": self.verified_customer_id,
                        "verify_failures": self.verify_failures,
                    }
                },
            )

    @classmethod
    def for_conversation(cls, db: Database, conversation: dict) -> "ToolContext":
        return cls(
            db=db,
            seller_id=conversation["seller_id"],
            conversation_id=conversation["conversation_id"],
            verified_customer_id=conversation.get("verified_customer_id"),
            verify_failures=conversation.get("verify_failures", 0),
        )


# ---------------------------------------------------------------- formatting helpers


def fmt_date(value: datetime | None) -> str | None:
    return None if value is None else f"{value.day} {value:%b %Y}"  # "2 Jan 2027"


def relative(value: datetime | None) -> str | None:
    if value is None:
        return None
    days = (value.date() - store_today()).days
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    if days > 1:
        return f"in {days} days"
    return f"{-days} day{'s' if days < -1 else ''} ago"


STATUS_MEANING = {
    "placed": "Order confirmed, not shipped yet.",
    "shipped": "Handed to the courier and on the way.",
    "out_for_delivery": "With the delivery person today.",
    "delivered": "Delivered.",
    "rto": "Delivery could not be completed; the parcel is going back to the seller (RTO).",
    "cancelled": "Order cancelled.",
}


def error(code: str, message: str, next_step: str) -> dict:
    return {"error": code, "message": message, "next_step": next_step}


NOT_VERIFIED = error(
    "not_verified",
    "The shopper has not been verified in this chat yet.",
    "Ask for the phone number used on the order and the order ID (or email), "
    "then call verify_customer. Do not share any order details before that.",
)


def order_summary(order: dict) -> dict:
    ship = order.get("shipment") or {}
    eta = ship.get("eta")
    late = bool(eta and order["status"] == "shipped" and eta.date() < store_today())
    return {
        "order_id": order["order_id"],
        "product": order["product_name"],
        "amount_inr": order["amount_inr"],
        "payment": "Cash on delivery" if order["payment_mode"] == "cod" else "Prepaid",
        "status": order["status"],
        "status_meaning": STATUS_MEANING[order["status"]],
        "placed_on": fmt_date(order["created_at"]),
        "delivered_on": fmt_date(order.get("delivered_at")),
        "courier": ship.get("courier"),
        "awb": ship.get("awb"),
        "eta": fmt_date(eta),
        "eta_relative": relative(eta),
        "is_late": late,
    }


def drop_empty(d: dict) -> dict:
    """Leave out null fields: fewer tokens, and nothing for the model to misread."""
    return {k: v for k, v in d.items() if v is not None}


# ---------------------------------------------------------------- input schemas


class VerifyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    phone: str = Field(min_length=6, max_length=20)
    order_id: str | None = Field(default=None, max_length=20)
    email: str | None = Field(default=None, max_length=120)


class NoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(min_length=3, max_length=20)


class PolicyQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=3, max_length=300)


class AwbInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    awb: str = Field(min_length=5, max_length=20)


# ---------------------------------------------------------------- the tools


def verify_customer(
    ctx: ToolContext, phone: str, order_id: str | None = None, email: str | None = None
) -> dict:
    if ctx.verify_failures >= MAX_VERIFY_FAILURES:
        return error(
            "locked",
            "Too many failed verification attempts in this chat.",
            "Do not try again. Tell the shopper a support agent will help them.",
        )
    if not order_id and not email:
        return error(
            "missing_proof",
            "Verification needs the phone plus an order ID or email.",
            "Ask the shopper for one of their order IDs (or their email).",
        )
    customer = ctx.db.customers.find_one(
        {"seller_id": ctx.seller_id, "phone_digits": phone_digits(phone)}, {"_id": 0}
    )
    ok = False
    if customer and order_id:
        ok = (
            ctx.db.orders.count_documents(
                {"order_id": order_id.strip().upper(), "customer_id": customer["customer_id"]}
            )
            == 1
        )
    if customer and email and not ok:
        ok = customer["email"].lower() == email.strip().lower()
    if not ok:
        ctx.verify_failures += 1
        ctx._save()
        # Never say WHICH part was wrong: that would help someone guess.
        left = MAX_VERIFY_FAILURES - ctx.verify_failures
        return {
            "verified": False,
            "attempts_left": left,
            "message": "Those details don't match our records.",
            "next_step": "Ask the shopper to re-check the phone number and order ID."
            if left
            else "Do not try again. Tell the shopper a support agent will help.",
        }
    ctx.verified_customer_id = customer["customer_id"]
    ctx.verify_failures = 0
    ctx._save()
    orders = ctx.db.orders.count_documents({"customer_id": customer["customer_id"]})
    return {
        "verified": True,
        "first_name": customer["name"].split()[0],
        "city": customer["city"],
        "orders_on_file": orders,
    }


def list_orders(ctx: ToolContext) -> dict:
    if not ctx.verified_customer_id:
        return NOT_VERIFIED
    orders = list(
        ctx.db.orders.find({"customer_id": ctx.verified_customer_id}, {"_id": 0})
        .sort("created_at", -1)
        .limit(10)
    )
    rows = [
        drop_empty(
            {k: s[k] for k in ("order_id", "product", "status", "placed_on", "eta", "delivered_on")}
        )
        # Bug found by the first eval run: without this flag the agent listed a late
        # order as "expected by 30 Dec" with no warning. Now late orders say so.
        | ({"is_late": True} if s["is_late"] else {})
        for s in map(order_summary, orders)
    ]
    active = [
        r["order_id"] for r in rows if r["status"] in ("placed", "shipped", "out_for_delivery")
    ]
    return {"orders": rows, "active_order_ids": active}


def _own_order(ctx: ToolContext, order_id: str) -> dict | None:
    return ctx.db.orders.find_one(
        {"order_id": order_id.strip().upper(), "customer_id": ctx.verified_customer_id}, {"_id": 0}
    )


def get_order(ctx: ToolContext, order_id: str) -> dict:
    if not ctx.verified_customer_id:
        return NOT_VERIFIED
    order = _own_order(ctx, order_id)
    if order is None:
        # Same answer whether it doesn't exist or belongs to someone else: no data leak.
        return error(
            "order_not_found",
            f"No order {order_id} for this shopper.",
            "Ask the shopper to check the order ID, or call list_orders.",
        )
    return drop_empty(order_summary(order))


def get_tracking(ctx: ToolContext, awb: str) -> dict:
    if not ctx.verified_customer_id:
        return NOT_VERIFIED
    order = ctx.db.orders.find_one(
        {"shipment.awb": awb.strip().upper(), "customer_id": ctx.verified_customer_id}, {"_id": 0}
    )
    if order is None:
        return error(
            "awb_not_found",
            f"No shipment {awb} for this shopper.",
            "Call get_order first and use the awb it returns.",
        )
    ship = order["shipment"]
    try:
        live = courier.track(ctx.db, ship["awb"])
    except courier.CourierUnavailable:
        # Degrade gracefully: the courier is down, but we still know the last scan.
        return {
            **error(
                "courier_unavailable",
                f"{ship['courier']} tracking is not responding right now.",
                "Share the last known status below, say it may be a few hours old, "
                "and offer to check again later.",
            ),
            "last_known": drop_empty(
                {
                    "status": ship["status"],
                    "last_scan_city": ship["last_scan_city"],
                    "last_scan_on": fmt_date(ship["last_scan_at"]),
                    "eta": fmt_date(ship["eta"]),
                }
            ),
        }
    last = live["scans"][-1]
    late = bool(
        live["eta"] and live["status"] == "in_transit" and live["eta"].date() < store_today()
    )
    return drop_empty(
        {
            "awb": live["awb"],
            "courier": live["courier"],
            "status": live["status"],
            "last_scan": f"{last['event']}, {last['city']}, {fmt_date(last['at'])}",
            "eta": fmt_date(live["eta"]),
            "eta_relative": relative(live["eta"]),
            "is_late": late,
            "days_late": (store_today() - live["eta"].date()).days if late else None,
        }
    )


def search_policies(ctx: ToolContext, query: str) -> dict:
    """Policies are public, so no verification. Filtered to THIS seller's documents."""
    from rag.store import search

    hits = search(ctx.db, ctx.seller_id, query, k=5)
    if not hits:
        return error(
            "no_policies",
            "This store has not uploaded any policy documents.",
            "Say you're not sure and offer to connect the support team.",
        )
    return {
        "results": [{"cite": f"{h['title']} > {h['section']}", "text": h["text"]} for h in hits],
        "how_to_use": "Answer only from these excerpts and cite the one you used. If none of "
        "them answers the question, say you're not sure and offer the support team.",
    }


# ---------------------------------------------------------------- registry


@dataclass
class Tool:
    name: str
    description: str
    schema: type[BaseModel]
    fn: object

    def definition(self) -> dict:
        """The JSON the API receives. Built from the pydantic model so the two never drift."""
        schema = self.schema.model_json_schema()
        props = {}
        for key, spec in schema.get("properties", {}).items():
            spec = dict(spec)
            spec.pop("title", None)
            if "anyOf" in spec:  # Optional[str] -> plain string; optional = not in required
                spec.update(next(s for s in spec.pop("anyOf") if s.get("type") != "null"))
                spec.pop("default", None)
            if key in FIELD_DOCS:
                spec["description"] = FIELD_DOCS[key]
            props[key] = spec
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": {
                "type": "object",
                "properties": props,
                "required": schema.get("required", []),
                "additionalProperties": False,
            },
        }


FIELD_DOCS = {
    "phone": "Phone number the shopper gave, any format (e.g. 98001 10137 or +91-98001-10137).",
    "order_id": "Order ID like ORD-1012.",
    "email": "Email the shopper gave, if they have no order ID.",
    "awb": "Courier tracking number (AWB) from get_order, like EK1234567890.",
    "query": "The shopper's policy question in plain words, e.g. 'can a sale item be returned'.",
}

TOOLS = [
    Tool(
        "verify_customer",
        "Verify the shopper's identity. Call this as soon as the shopper has given their phone "
        "number AND an order ID (or email), before any other tool. Until it returns "
        "verified: true you must not share any order information.",
        VerifyInput,
        verify_customer,
    ),
    Tool(
        "list_orders",
        "List the verified shopper's recent orders (newest first) with status. Call it when "
        "the shopper asks about 'my order' without saying which one, or asks about all orders.",
        NoInput,
        list_orders,
    ),
    Tool(
        "get_order",
        "Get one order's details: product, amount, payment, status, courier, AWB, ETA and "
        "whether it is late. Call it when the shopper asks about a specific order.",
        OrderInput,
        get_order,
    ),
    Tool(
        "get_tracking",
        "Get live courier tracking for a shipment by AWB: latest scan, city, ETA, days late. "
        "Call it after get_order when the order is shipped or out for delivery and the shopper "
        "wants to know where it is or when it will arrive.",
        AwbInput,
        get_tracking,
    ),
    Tool(
        "search_policies",
        "Search this store's own policy documents (returns, exchanges, refunds, cash on "
        "delivery, shipping charges and times, cancellation, address change). Call it for "
        "ANY question about the store's rules, fees, time limits or what is allowed, before "
        "answering. No verification is needed. Returns the 5 most relevant excerpts.",
        PolicyQuery,
        search_policies,
    ),
]
BY_NAME = {t.name: t for t in TOOLS}


def definitions() -> list[dict]:
    return [t.definition() for t in TOOLS]


def execute(ctx: ToolContext, name: str, raw_input: dict) -> tuple[dict, bool]:
    """Run one tool call. Returns (result, is_error). Never raises for bad model input."""
    tool = BY_NAME.get(name)
    if tool is None:
        return error(
            "unknown_tool", f"There is no tool named {name}.", f"Use one of: {', '.join(BY_NAME)}."
        ), True
    try:
        args = tool.schema.model_validate(raw_input or {})
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(map(str, x['loc'])) or 'input'}: {x['msg']}" for x in e.errors()
        )
        return error("invalid_input", problems, "Fix the input and call the tool again."), True
    result = tool.fn(ctx, **args.model_dump())
    return result, "error" in result and result["error"] not in ("courier_unavailable",)

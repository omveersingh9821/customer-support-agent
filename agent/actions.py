"""Phase 5 tools the model can call for returns, cancellations and handoff.

They run in the HOST, not in an MCP server, because they are about the conversation
and the approval workflow, not about one store platform. They reach the store through
the store server's INTERNAL tools (get_order_facts, create_return, ...), which the
model never sees.

The model can ASK for a write. It cannot make one:

    request_return ─► rules in code ─► pending action ─► workflow ─► auto rule or seller
                      (never trusts        (business         (LangGraph,      click
                       the model's          record)           paused)           │
                       earlier check)                                           ▼
                                                              execute via MCP (the only
                                                              caller of a write tool)
"""

from agent import handoff, returns, workflow
from connectors.common import error

_ORDER_ID = {
    "type": "string",
    "minLength": 3,
    "maxLength": 20,
    "description": "The order ID: ORD- followed by digits (e.g. ORD-0000).",
}

DEFINITIONS = [
    {
        "name": "check_return_eligibility",
        "description": "Check whether a verified shopper's order can be returned or exchanged, "
        "using the store's rules. Call it as soon as you know which order, BEFORE asking for "
        "details or promising anything: it says at once if the order can't be returned at "
        "all (window closed, already requested, not delivered). reason_type and resolution "
        "are optional; without them it lists what it still needs. reason_type changes the "
        "rules: damaged, defective or wrong items have a 48-hour limit and need photos, but "
        "are accepted even for sale items and innerwear. Photos count only if the shopper "
        "attached them in this chat. Needs verification.",
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": _ORDER_ID,
                "reason_type": {"type": "string", "enum": returns.REASON_TYPES},
                "resolution": {"type": "string", "enum": ["refund", "exchange"]},
            },
            "required": ["order_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "request_return",
        "description": "Submit a return or exchange request after the shopper has confirmed "
        "the order, the reason and refund vs exchange. The store's rules are checked again. "
        "The request is approved by a store rule or by the seller; never tell the shopper it "
        "is approved unless the result says so. Calling it twice for the same order is safe.",
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": _ORDER_ID,
                "reason_type": {"type": "string", "enum": returns.REASON_TYPES},
                "reason_details": {
                    "type": "string",
                    "minLength": 3,
                    "maxLength": 300,
                    "description": "The shopper's reason in their words.",
                },
                "resolution": {"type": "string", "enum": ["refund", "exchange"]},
            },
            "required": ["order_id", "reason_type", "reason_details", "resolution"],
            "additionalProperties": False,
        },
    },
    {
        "name": "request_cancellation",
        "description": "Ask to cancel a verified shopper's order. Only orders not yet "
        "dispatched (status placed) can be cancelled; for shipped orders explain refusing "
        "delivery or a return instead. Like returns, it may need the seller's approval.",
        "input_schema": {
            "type": "object",
            "properties": {"order_id": _ORDER_ID},
            "required": ["order_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_request_status",
        "description": "The verified shopper's return, exchange and cancellation requests "
        "with their current status (waiting for the seller, approved, rejected, pickup "
        "date). Use it for 'what happened to my return?'.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "handoff_to_human",
        "description": "Hand this chat to a human support agent and stop replying. Use it "
        "when the shopper asks for a person, is upset or threatening complaints or legal "
        "action, when the store's rules don't cover the case, or when you can't resolve it. "
        "Write a card a busy agent can act on in under 30 seconds: short, specific, with "
        "order IDs. After calling it, tell the shopper a person will reply in this chat.",
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "enum": handoff.REASONS[:5]},
                "customer_intent": {
                    "type": "string",
                    "maxLength": 150,
                    "description": "What the shopper wants, one line.",
                },
                "summary": {
                    "type": "string",
                    "maxLength": 450,
                    "description": "What happened so far, under 60 words.",
                },
                "tried": {
                    "type": "string",
                    "maxLength": 200,
                    "description": "What you already checked or did.",
                },
                "suggested_next": {
                    "type": "string",
                    "maxLength": 200,
                    "description": "The first thing the human should do.",
                },
            },
            "required": ["reason", "customer_intent", "summary", "tried", "suggested_next"],
            "additionalProperties": False,
        },
    },
]
NAMES = {d["name"] for d in DEFINITIONS}
NEEDS_VERIFICATION = NAMES - {"handoff_to_human"}


def photo_count(ctx) -> int:
    if not ctx.conversation_id:
        return 0
    return ctx.db.chat_photos.count_documents({"conversation_id": ctx.conversation_id})


def _facts(ctx, order_id: str) -> tuple[dict | None, dict | None]:
    from agent import tools

    facts, is_error = tools.call_internal(
        ctx.db, ctx.seller_id, ctx.verified_customer_id, "get_order_facts", {"order_id": order_id}
    )
    return (None, facts) if is_error or "error" in facts else (facts, None)


def _action_view(action: dict) -> dict:
    """What the model sees about a request: status in plain words, no internals."""
    status = action["status"]
    plain = {
        "pending_approval": "waiting for the seller's approval (usually within 24 hours)",
        "approved": "approved, being processed",
        "executed": "approved and done",
        "rejected": "rejected by the seller",
        "failed": "could not be completed automatically; a support agent is taking over",
        "blocked": "could not be completed; a support agent is taking over",
        "new": "being checked",
    }[status]
    out = {
        "request_id": action["action_id"],
        "type": action["type"],
        "order_id": action["order_id"],
        "status": status,
        "meaning": plain,
    }
    if action.get("rule"):
        out["approved_by"] = "store rule (automatic)"
    if status == "rejected" and action.get("note"):
        out["seller_note"] = action["note"]
    if status == "executed" and action.get("result"):
        r = action["result"]
        out |= {k: r[k] for k in ("return_id", "pickup_date", "pickup_courier") if k in r}
    return out


def _submit(ctx, type_: str, facts: dict, details: dict, summary: str) -> dict:
    """Create the pending action (or return the open one) and run the workflow."""
    open_one = workflow.open_action_for(ctx.db, ctx.seller_id, facts["order_id"], type_)
    if open_one:
        return {"already_requested": True, **_action_view(open_one)}
    action = workflow.create_action(
        ctx.db,
        type=type_,
        seller_id=ctx.seller_id,
        conversation_id=ctx.conversation_id,
        customer_id=ctx.verified_customer_id,
        facts=facts,
        details=details,
        summary=summary,
    )
    action = workflow.start(ctx.db, action["action_id"])
    # The tool result already tells the model the outcome: don't repeat it next turn.
    ctx.db.store_updates.update_many(
        {"action_id": action["action_id"]}, {"$set": {"delivered": True, "shown_in_reply": True}}
    )
    view = _action_view(action)
    view["tell_the_shopper"] = {
        # Eval bug (Phase 7): the bot sometimes dropped the pickup date. Name what to say.
        "executed": "It's done. Tell the shopper: the request ID, the pickup date and "
        "courier (for a return), and when and where the refund goes.",
        "pending_approval": "The request is submitted and waiting for the seller. Do NOT say "
        "it is approved. Say they'll get an update in this chat, usually within 24 hours.",
    }.get(action["status"], "Say a support agent will take over and reply here.")
    return view


def run(ctx, name: str, args: dict) -> tuple[dict, bool]:
    if name == "handoff_to_human":
        return _handoff(ctx, args)
    if name == "get_request_status":
        return _status(ctx), False

    order_id = str(args.get("order_id", "")).strip().upper().lstrip("#")
    facts, err = _facts(ctx, order_id)
    if err:
        return err, True
    if name == "request_cancellation":
        if facts["status"] != "placed":
            return {
                "order_id": order_id,
                "cancellable": False,
                "status": facts["status"],
                "why": "Only orders not yet dispatched can be cancelled.",
                "next_step": "For a shipped order, explain they can refuse the delivery "
                "or request a return after delivery (check search_policies).",
            }, False
        return _submit(
            ctx,
            "cancel",
            facts,
            {},
            f"Cancel {order_id} ({facts['product']}, "
            f"₹{facts['amount_inr']}, {facts['payment_mode']})",
        ), False

    rules, _ = returns.seller_rules(ctx.db, ctx.seller_id)
    check = returns.check_return(
        facts, args.get("reason_type"), args.get("resolution"), photo_count(ctx), rules
    )
    if name == "check_return_eligibility" or check["eligible"] is not True:
        check["photos_attached"] = photo_count(ctx)
        return check, False
    details = {
        "reason": f"{args['reason_type']}: {args['reason_details']}",
        "reason_type": args["reason_type"],
        "resolution": args["resolution"],
        "refund_to": check.get("refund_to"),
    }
    summary = (
        f"{args['resolution'].title()} for {order_id} ({facts['product']}, "
        f"₹{facts['amount_inr']}, delivered {check.get('delivered_on')}): "
        f"{args['reason_details']}"
    )
    return _submit(ctx, "return", facts, details, summary), False


def _status(ctx) -> dict:
    from agent import tools

    actions = list(
        ctx.db.pending_actions.find(
            {"seller_id": ctx.seller_id, "customer_id": ctx.verified_customer_id}, {"_id": 0}
        )
        .sort("created_at", -1)
        .limit(10)
    )
    returns_, _ = tools.call_internal(
        ctx.db, ctx.seller_id, ctx.verified_customer_id, "list_returns", {}
    )
    return {
        "requests": [_action_view(a) for a in actions],
        "returns_on_record": returns_.get("returns", []),
    }


def _handoff(ctx, args: dict) -> tuple[dict, bool]:
    if not ctx.conversation_id:
        return error("no_conversation", "Handoff needs a saved chat.", "Continue normally."), True
    args = handoff.repair_card(args)
    problem = handoff.validate_card(
        args.get("customer_intent", ""),
        args.get("summary", ""),
        args.get("tried", ""),
        args.get("suggested_next", ""),
    )
    if problem:
        ctx.handoff_failures += 1
        if ctx.handoff_failures < 2:
            code = "card_too_long" if "words" in problem else "card_invalid"
            return error(code, problem, "Fix it and call handoff_to_human again."), True
        # Reaching a person matters more than a neat card: build it from the chat instead.
        card = handoff.auto_handoff(
            ctx.db,
            ctx.conversation_id,
            args.get("reason") or "shopper_asked",
            (
                args.get("summary")
                or args.get("customer_intent")
                or f"Bot's card was rejected: {problem}"
            ),
        )
        return {
            "handed_off": True,
            "handoff_id": card["handoff_id"],
            "tell_the_shopper": "A member of the support team will reply in this chat. "
            "Do not promise a time unless you know it.",
        }, False
    card = handoff.create(
        ctx.db,
        ctx.conversation_id,
        args["reason"],
        customer_intent=args["customer_intent"],
        summary=args["summary"],
        tried=args["tried"],
        suggested_next=args["suggested_next"],
        by="model",
    )
    return {
        "handed_off": True,
        "handoff_id": card["handoff_id"],
        "tell_the_shopper": "A member of the support team will reply in this chat. "
        "Do not promise a time unless you know it.",
    }, False

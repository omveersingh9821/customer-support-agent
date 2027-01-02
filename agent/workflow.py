"""The approval workflow for actions that change the store (returns, cancellations).

    decide ──► await_seller ──► record_decision ──► execute ──► notify ──► END
      │  (auto-approve rule?        │ (interrupt: pause        │ approved      ▲
      │   then skip the wait)       │  until the seller        └── rejected ───┘
                                       clicks)

Two stores of truth, on purpose:
- `pending_actions` (MongoDB) is the BUSINESS record: what was asked, its status, who
  decided, the result. The seller inbox and the shopper's "status?" question read it.
- The LangGraph CHECKPOINT (MongoDB, `workflow_checkpoints`) is WHERE the workflow is:
  paused at await_seller, waiting. It survives restarts: a seller can click "Approve"
  hours later, on a different server process, and the same thread (thread_id =
  action_id) continues from the pause.

THE RESUME TRAP. When the seller's decision resumes the graph, LangGraph re-runs the
paused node (await_seller) from its FIRST line; interrupt() then returns the decision.
So await_seller has no side effects before interrupt(), every status change is a
conditional update ("only if still pending"), and the write tool is called with the
action id as its idempotency key. Running any node twice is harmless.

THE WRITE GUARD. `execute` re-reads the action from the database and refuses unless its
status is exactly "approved" (by the seller or a named rule). It is the only caller of a
write tool in the codebase (see tools.call_internal and the tests).
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TypedDict

from langgraph.checkpoint.mongodb import MongoDBSaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt
from pymongo.database import Database

from agent import returns

OPEN_STATUSES = ["new", "pending_approval", "approved"]


class State(TypedDict, total=False):
    action_id: str
    decision: dict  # {"approved": bool, "by": str, "note": str}


@dataclass
class Ctx:
    db: Database


# ---------------------------------------------------------------- the business record


def now() -> datetime:
    return datetime.now(UTC)


def get_action(db: Database, action_id: str) -> dict | None:
    return db.pending_actions.find_one({"action_id": action_id}, {"_id": 0})


def set_status(db: Database, action_id: str, status: str, expect: list[str], **fields) -> bool:
    """Change status only if the action is still in one of `expect` (idempotent)."""
    r = db.pending_actions.update_one(
        {"action_id": action_id, "status": {"$in": expect}},
        {
            "$set": {"status": status, "updated_at": now(), **fields},
            "$push": {"history": {"status": status, "at": now(), **fields}},
        },
    )
    return r.modified_count == 1


def create_action(
    db: Database,
    *,
    type: str,
    seller_id: str,
    conversation_id: str | None,
    customer_id: str,
    facts: dict,
    details: dict,
    summary: str,
) -> dict:
    doc = {
        "action_id": f"ACT-{uuid.uuid4().hex[:8].upper()}",
        "type": type,  # "return" | "cancel"
        "seller_id": seller_id,
        "conversation_id": conversation_id,
        "customer_id": customer_id,
        "order_id": facts["order_id"],
        "facts": facts,
        "details": details,
        "summary": summary,
        "status": "new",
        "rule": None,
        "decided_by": None,
        "note": None,
        "result": None,
        "created_at": now(),
        "history": [{"status": "new", "at": now()}],
    }
    db.pending_actions.insert_one(dict(doc))
    return doc


def open_action_for(db: Database, seller_id: str, order_id: str, type: str) -> dict | None:
    return db.pending_actions.find_one(
        {
            "seller_id": seller_id,
            "order_id": order_id,
            "type": type,
            "status": {"$in": OPEN_STATUSES},
        },
        {"_id": 0},
    )


# ---------------------------------------------------------------- graph nodes


def decide(state: State, runtime: Runtime[Ctx]) -> dict:
    db = runtime.context.db
    action = get_action(db, state["action_id"])
    _, approval_rules = returns.seller_rules(db, action["seller_id"])
    rule = returns.matching_rule(action["type"], action["facts"], approval_rules)
    if rule:
        set_status(
            db, action["action_id"], "approved", ["new"], rule=rule, decided_by=f"rule:{rule}"
        )
        return {"decision": {"approved": True, "by": f"rule:{rule}"}}
    set_status(db, action["action_id"], "pending_approval", ["new"])
    # Phase 10: tell the seller on WhatsApp too (Approve / Reject buttons)
    from channels import notify

    notify.approval_needed(db, get_action(db, action["action_id"]))
    return {}


def await_seller(state: State) -> dict:
    if state.get("decision"):
        return {}  # an auto-approve rule already decided
    # Nothing with side effects above this line: on resume, this node runs again from here.
    decision = interrupt({"action_id": state["action_id"], "waiting_for": "seller decision"})
    return {"decision": decision}


def record_decision(state: State, runtime: Runtime[Ctx]) -> dict:
    d = state["decision"]
    if d.get("by", "").startswith("rule:"):
        return {}
    set_status(
        runtime.context.db,
        state["action_id"],
        "approved" if d.get("approved") else "rejected",
        ["pending_approval"],
        decided_by=d.get("by") or "seller",
        note=d.get("note"),
    )
    return {}


def after_decision(state: State) -> str:
    return "execute" if state["decision"].get("approved") else "notify"


def execute(state: State, runtime: Runtime[Ctx]) -> dict:
    from agent import tools  # late import: tools imports this module

    db = runtime.context.db
    action = get_action(db, state["action_id"])
    if action["status"] == "executed":
        return {}  # already done on an earlier run
    if action["status"] != "approved":  # THE WRITE GUARD
        set_status(
            db, action["action_id"], "blocked", OPEN_STATUSES, result={"error": "not_approved"}
        )
        return {}
    if action["type"] == "return":
        name = "create_return"
        args = {
            "order_id": action["order_id"],
            "reason": action["details"]["reason"],
            "resolution": action["details"]["resolution"],
        }
    else:
        name, args = "cancel_order", {"order_id": action["order_id"]}
    result, is_error = tools.call_internal(
        db,
        action["seller_id"],
        action["customer_id"],
        name,
        args | {"idempotency_key": action["action_id"]},
        approved_action=action,
    )
    if is_error or result.get("error"):
        set_status(db, action["action_id"], "failed", ["approved"], result=result)
    else:
        set_status(
            db, action["action_id"], "executed", ["approved"], result=result, executed_at=now()
        )
    return {}


def notify(state: State, runtime: Runtime[Ctx]) -> dict:
    db = runtime.context.db
    action = get_action(db, state["action_id"])
    text = update_text(action)
    # One update per (action, outcome): a re-run can't notify twice.
    db.store_updates.update_one(
        {"action_id": action["action_id"], "event": action["status"]},
        {
            "$setOnInsert": {
                "conversation_id": action["conversation_id"],
                "seller_id": action["seller_id"],
                "text": text,
                "delivered": False,
                "created_at": now(),
            }
        },
        upsert=True,
    )
    if action["status"] in ("failed", "blocked") and action["conversation_id"]:
        from agent import handoff

        handoff.auto_handoff(
            db,
            action["conversation_id"],
            "cannot_resolve",
            f"{action['type']} {action['order_id']} could not be completed: "
            f"{(action.get('result') or {}).get('message', action['status'])}",
        )
    return {}


def update_text(action: dict) -> str:
    """A factual store update. The model turns it into a friendly reply next turn."""
    what = "return" if action["type"] == "return" else "cancellation"
    head = f"Store update for request {action['action_id']} ({what} of {action['order_id']}):"
    r = action.get("result") or {}
    if action["status"] == "executed" and action["type"] == "return":
        who = "approved automatically" if action.get("rule") else "approved by the seller"
        return (
            f"{head} {who}. Return {r.get('return_id')} created; reverse pickup by "
            f"{r.get('pickup_courier', 'our courier')} on {r.get('pickup_date')}. Refund to "
            f"the {action['details'].get('refund_to', 'original payment method')} within 5 "
            "to 7 working days after the item passes quality check."
        )
    if action["status"] == "executed":
        return f"{head} the order has been cancelled."
    if action["status"] == "rejected":
        note = action.get("note") or "no reason given"
        return (
            f"{head} REJECTED by the seller. Seller's note: {note}. Explain this kindly "
            "and offer to connect a support agent."
        )
    return (
        f"{head} could not be completed automatically. A support agent has been asked to take over."
    )


# ---------------------------------------------------------------- graph and runners


def _mongomock_compat(db: Database) -> None:
    """mongomock (tests, memory mode) lacks the `sort` option pymongo 4.x passes to
    UpdateOne in bulk writes, which the checkpointer uses. Real MongoDB needs nothing."""
    if not type(db.client).__module__.startswith("mongomock"):
        return
    from mongomock.collection import BulkOperationBuilder

    if getattr(BulkOperationBuilder.add_update, "_compat", False):
        return
    original = BulkOperationBuilder.add_update

    def add_update(self, *args, sort=None, **kwargs):
        return original(self, *args, **kwargs)

    add_update._compat = True
    BulkOperationBuilder.add_update = add_update


def build_graph(db: Database):
    _mongomock_compat(db)
    g = StateGraph(State, context_schema=Ctx)
    for name, fn in [
        ("decide", decide),
        ("await_seller", await_seller),
        ("record_decision", record_decision),
        ("execute", execute),
        ("notify", notify),
    ]:
        g.add_node(name, fn)
    g.add_edge(START, "decide")
    g.add_edge("decide", "await_seller")
    g.add_edge("await_seller", "record_decision")
    g.add_conditional_edges("record_decision", after_decision, ["execute", "notify"])
    g.add_edge("execute", "notify")
    g.add_edge("notify", END)
    saver = MongoDBSaver(
        db.client,
        db_name=db.name,
        checkpoint_collection_name="workflow_checkpoints",
        writes_collection_name="workflow_checkpoint_writes",
    )
    return g.compile(checkpointer=saver)


def _config(action_id: str) -> dict:
    return {"configurable": {"thread_id": action_id}}


def start(db: Database, action_id: str) -> dict:
    """Run until the workflow finishes or pauses for the seller. Returns the action."""
    build_graph(db).invoke({"action_id": action_id}, _config(action_id), context=Ctx(db))
    return get_action(db, action_id)


class DecisionError(Exception):
    pass


def decide_action(
    db: Database, action_id: str, approved: bool, by: str = "seller", note: str | None = None
) -> dict:
    """The seller's click. Resumes the paused thread (works after a restart too)."""
    action = get_action(db, action_id)
    if action is None:
        raise DecisionError(f"No action {action_id}")
    if action["status"] != "pending_approval":
        raise DecisionError(f"{action_id} is already {action['status']}")
    graph = build_graph(db)  # a fresh graph: nothing is kept in memory between requests
    graph.invoke(
        Command(resume={"approved": approved, "by": by, "note": note}),
        _config(action_id),
        context=Ctx(db),
    )
    return get_action(db, action_id)


def is_paused(db: Database, action_id: str) -> bool:
    return bool(build_graph(db).get_state(_config(action_id)).next)

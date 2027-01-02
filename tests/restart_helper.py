"""Run one step of the restart test in its OWN process (see tests/test_restart.py).

python -m tests.restart_helper start  <uri> <db>          -> prints the action id
python -m tests.restart_helper decide <uri> <db> <action> -> prints the final status
"""

import json
import sys

from pymongo import MongoClient

from agent import tools, workflow
from store.seed import seed


def main() -> None:
    step, uri, name = sys.argv[1:4]
    db = MongoClient(uri, tz_aware=True)[name]
    if step == "start":
        seed(db, validators=True)
        db.conversations.insert_one(
            {"conversation_id": "conv_restart", "seller_id": "desi-threads"}
        )
        ctx = tools.ToolContext(db=db, seller_id="desi-threads", conversation_id="conv_restart")
        assert tools.verify_customer(ctx, "98004 10548", "ORD-1026")["verified"]
        result, _ = tools.execute(ctx, "request_return", {
            "order_id": "ORD-1026", "reason_type": "size_or_fit",
            "reason_details": "too big", "resolution": "refund"})  # fmt: skip
        print(json.dumps({"action_id": result["request_id"], "status": result["status"]}))
    else:
        action = workflow.decide_action(db, sys.argv[4], approved=True, by="seller")
        print(json.dumps({"status": action["status"], "result": action["result"],
                          "paused": workflow.is_paused(db, sys.argv[4])}))  # fmt: skip


if __name__ == "__main__":
    main()

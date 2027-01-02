"""Exit criterion: a paused return resumes correctly after a server RESTART.

Process 1 starts a return; the workflow pauses waiting for the seller; process 1 exits.
Process 2 is a brand-new Python process with nothing in memory. It resumes the same
LangGraph thread from the MongoDB checkpoint, executes the return and notifies the chat.

Needs a real MongoDB shared by both processes: MONGODB_TEST_URI if set (any MongoDB,
e.g. a local mongod), otherwise Atlas (MONGODB_URI). Uses a throwaway database.
Run: uv run pytest -m integration tests/test_restart.py
"""

import json
import os
import subprocess
import sys
import uuid

import pytest
from dotenv import load_dotenv
from pymongo import MongoClient

pytestmark = pytest.mark.integration


def step(*args: str) -> dict:
    out = subprocess.run([sys.executable, "-m", "tests.restart_helper", *args],
                         capture_output=True, text=True, timeout=120, check=True)  # fmt: skip
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_paused_return_survives_a_process_restart():
    load_dotenv(".env")
    uri = os.getenv("MONGODB_TEST_URI") or os.getenv("MONGODB_URI")
    if not uri:
        pytest.skip("no MongoDB configured")
    name = f"restart_test_{uuid.uuid4().hex[:8]}"
    client = MongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=5000)
    try:
        first = step("start", uri, name)  # process 1: pause, then exit
        assert first["status"] == "pending_approval"
        db = client[name]
        assert db.workflow_checkpoints.count_documents({"thread_id": first["action_id"]}) > 0
        assert db.returns.count_documents({"order_id": "ORD-1026"}) == 0

        second = step("decide", uri, name, first["action_id"])  # process 2: fresh memory
        assert second["status"] == "executed" and not second["paused"]
        assert db.returns.count_documents({"order_id": "ORD-1026"}) == 1
        update = db.store_updates.find_one({"action_id": first["action_id"]})
        assert (
            update["conversation_id"] == "conv_restart"
            and "approved by the seller" in update["text"]
        )
    finally:
        client.drop_database(name)
        client.close()

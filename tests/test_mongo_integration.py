"""Integration tests against a real MongoDB (your Atlas cluster).

Skipped unless MONGODB_URI is set. They use a separate database
(seller_support_integration_test) and drop it afterwards, so your dev data is safe.

  uv run pytest -m integration
"""

import os
from datetime import UTC, datetime

import pytest
from dotenv import load_dotenv
from pymongo import MongoClient
from pymongo.errors import WriteError

from store import db
from store.seed import seed

load_dotenv()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("MONGODB_URI"), reason="MONGODB_URI not set"),
]

TEST_DB = "seller_support_integration_test"


@pytest.fixture(scope="module")
def real_db():
    client = MongoClient(os.environ["MONGODB_URI"], tz_aware=True, serverSelectionTimeoutMS=8000)
    database = client[TEST_DB]
    seed(database, validators=True)
    yield database
    client.drop_database(TEST_DB)
    client.close()


def test_seed_and_read_back(real_db):
    assert real_db.orders.count_documents({}) == 50
    assert db.get_order(real_db, "ORD-1012", "desi-threads")["customer"]["name"]


def test_indexes_exist(real_db):
    assert "order_id_1" in real_db.orders.index_information()


def test_validator_rejects_bad_status(real_db):
    with pytest.raises(WriteError):
        real_db.orders.insert_one(
            {
                "order_id": "ORD-BAD",
                "seller_id": "desi-threads",
                "customer_id": "CUST-001",
                "amount_inr": 100,
                "payment_mode": "cod",
                "status": "teleported",  # not an allowed status
                "created_at": datetime.now(UTC),
            }
        )

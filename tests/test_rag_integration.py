"""Phase 3 on the real stack (Atlas + the configured vector store, e.g. Qdrant).

    uv run pytest -m integration

Uses its own seller_id and deletes everything it wrote. Real embeddings (cached).
"""

import os
import time
from pathlib import Path

import pytest
from dotenv import load_dotenv

pytestmark = pytest.mark.integration
SELLER = "itest-desi-threads"


@pytest.fixture
def live_db():
    load_dotenv()
    if not os.getenv("MONGODB_URI"):
        pytest.skip("MONGODB_URI not set")
    from rag.store import delete_document, ensure_policy_indexes, list_documents
    from store.db import get_client

    db = get_client()[os.getenv("MONGODB_DB", "seller_support")]
    ensure_policy_indexes(db)
    yield db
    for doc in list_documents(db, SELLER):
        delete_document(db, SELLER, doc["doc_id"])


def test_reupload_switches_versions_with_no_gap_and_no_stale_chunks(live_db):
    from rag import vectors
    from rag.store import ingest, search

    original = Path("data/policies/desi-threads/returns.md").read_bytes()
    edited = original.replace(b"within **7 days of delivery**", b"within **10 days of delivery**")
    question = "how many days do I have to return an item?"

    ingest(live_db, SELLER, "returns.md", original)
    assert "7 days" in search(live_db, SELLER, question, k=1)[0]["text"]

    result = ingest(live_db, SELLER, "returns.md", edited)
    assert result["replaced_chunks"] == 9
    top = search(live_db, SELLER, question, k=1)[0]  # immediately: no gap
    assert "10 days" in top["text"]

    time.sleep(2)
    stale = live_db.policy_chunks.count_documents(
        {"seller_id": SELLER, "text": {"$regex": "7 days of delivery"}}
    )
    assert stale == 0
    if vectors.store_name(live_db) == "qdrant":
        points = (
            vectors.qdrant()
            .count(
                vectors.qdrant_collection(), exact=True, count_filter=vectors._qdrant_filter(SELLER)
            )
            .count
        )
        assert points == 9  # old version's vectors gone too

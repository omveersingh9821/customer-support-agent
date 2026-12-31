"""Where policy chunk vectors live: Qdrant Cloud (default when configured), Atlas Vector
Search, or plain Python (the in-memory test store).

MongoDB stays the source of truth for chunk TEXT, documents and versions. A vector
store only answers "which chunk_ids are nearest to this vector, for this seller and
these versions?". Keeping that behind one small interface means the rest of the RAG
code doesn't care which store is used, and Phase 9 can compare them.

  VECTOR_STORE=qdrant   Qdrant Cloud (CLUSTER_END_POINT + VECTOR_DB api key in .env)
  VECTOR_STORE=atlas    Atlas Vector Search on the policy_chunks collection
  (mongomock store)     always local: cosine over the seller's chunks in Python

Qdrant points: id = uuid5(chunk_id); payload = {chunk_id, seller_id, doc_id, version}.
"""

import os
import time
import uuid
from functools import lru_cache

from pymongo.database import Database

from rag import embeddings
from store.db import is_real_mongo

QDRANT_NAMESPACE = uuid.UUID("6f1c2a52-6c39-4a8e-9a43-0d7b5e3f9c11")


def store_name(db: Database) -> str:
    if not is_real_mongo(db):
        return "local"
    default = "qdrant" if os.getenv("CLUSTER_END_POINT") else "atlas"
    return os.getenv("VECTOR_STORE", default).lower()


# ---------------------------------------------------------------- Qdrant


def qdrant_collection() -> str:
    return os.getenv("QDRANT_COLLECTION", "seller_policy_chunks")


@lru_cache(maxsize=1)
def qdrant():
    from qdrant_client import QdrantClient

    return QdrantClient(
        url=os.environ["CLUSTER_END_POINT"], api_key=os.getenv("VECTOR_DB"), timeout=30
    )


def _ensure_qdrant_collection(dims: int) -> None:
    from qdrant_client import models

    client, name = qdrant(), qdrant_collection()
    if not client.collection_exists(name):
        client.create_collection(
            name, vectors_config=models.VectorParams(size=dims, distance=models.Distance.COSINE)
        )
    # Payload indexes make filtered search fast (and Qdrant Cloud may require them).
    for field in ("seller_id", "doc_id", "version"):
        client.create_payload_index(name, field, models.PayloadSchemaType.KEYWORD)


def _point_id(chunk_id: str) -> str:
    return str(uuid.uuid5(QDRANT_NAMESPACE, chunk_id))


def _qdrant_filter(
    seller_id: str,
    doc_id: str | None = None,
    versions: list[str] | None = None,
    not_version: str | None = None,
):
    from qdrant_client import models

    must = [models.FieldCondition(key="seller_id", match=models.MatchValue(value=seller_id))]
    if doc_id:
        must.append(models.FieldCondition(key="doc_id", match=models.MatchValue(value=doc_id)))
    if versions is not None:
        must.append(models.FieldCondition(key="version", match=models.MatchAny(any=versions)))
    must_not = []
    if not_version:
        must_not.append(
            models.FieldCondition(key="version", match=models.MatchValue(value=not_version))
        )
    return models.Filter(must=must, must_not=must_not or None)


# ---------------------------------------------------------------- the interface


def ensure(db: Database, dims: int) -> None:
    if store_name(db) == "qdrant":
        _ensure_qdrant_collection(dims)


def add(db: Database, chunks: list[dict]) -> None:
    """chunks: the policy_chunks documents just inserted (with embedding)."""
    if store_name(db) != "qdrant":
        return  # atlas and local read the embedding straight from MongoDB
    from qdrant_client import models

    qdrant().upsert(
        qdrant_collection(),
        wait=True,
        points=[
            models.PointStruct(
                id=_point_id(c["chunk_id"]),
                vector=c["embedding"],
                payload={k: c[k] for k in ("chunk_id", "seller_id", "doc_id", "version")},
            )
            for c in chunks
        ],
    )


def remove(db: Database, seller_id: str, doc_id: str, keep_version: str | None = None) -> None:
    """Delete a document's vectors: all versions, or all but keep_version."""
    if store_name(db) != "qdrant":
        return
    from qdrant_client import models

    qdrant().delete(
        qdrant_collection(),
        wait=True,
        points_selector=models.FilterSelector(
            filter=_qdrant_filter(seller_id, doc_id, not_version=keep_version)
        ),
    )


def count(db: Database, seller_id: str, version: str, probe: list[float], limit: int) -> int:
    """How many of this version's chunks the vector store can find right now."""
    name = store_name(db)
    if name == "local":
        return limit
    if name == "qdrant":
        return (
            qdrant()
            .count(
                qdrant_collection(),
                exact=True,
                count_filter=_qdrant_filter(seller_id, versions=[version]),
            )
            .count
        )
    from rag.store import VECTOR_INDEX

    return len(
        list(
            db.policy_chunks.aggregate(
                [
                    {
                        "$vectorSearch": {
                            "index": VECTOR_INDEX,
                            "path": "embedding",
                            "queryVector": probe,
                            "numCandidates": 200,
                            "limit": limit,
                            "filter": {"seller_id": seller_id, "version": version},
                        }
                    },
                    {"$project": {"_id": 1}},
                ]
            )
        )
    )


def nearest(
    db: Database, seller_id: str, vector: list[float], versions: list[str], limit: int
) -> list[tuple[str, float]]:
    """[(chunk_id, similarity)] best first, only this seller's active versions."""
    name = store_name(db)
    if name == "qdrant":
        hits = (
            qdrant()
            .query_points(
                qdrant_collection(),
                query=vector,
                limit=limit,
                query_filter=_qdrant_filter(seller_id, versions=versions),
                with_payload=["chunk_id"],
            )
            .points
        )
        return [(h.payload["chunk_id"], h.score) for h in hits]
    if name == "atlas":
        from rag.store import VECTOR_INDEX

        rows = db.policy_chunks.aggregate(
            [
                {
                    "$vectorSearch": {
                        "index": VECTOR_INDEX,
                        "path": "embedding",
                        "queryVector": vector,
                        "numCandidates": max(100, limit * 10),
                        "limit": limit,
                        "filter": {"seller_id": seller_id, "version": {"$in": versions}},
                    }
                },
                {"$project": {"_id": 0, "chunk_id": 1, "score": {"$meta": "vectorSearchScore"}}},
            ]
        )
        return [(r["chunk_id"], r["score"]) for r in rows]
    rows = db.policy_chunks.find(
        {"seller_id": seller_id, "version": {"$in": versions}},
        {"_id": 0, "chunk_id": 1, "embedding": 1},
    )
    scored = sorted(
        ((r["chunk_id"], embeddings.cosine(vector, r["embedding"])) for r in rows),
        key=lambda x: -x[1],
    )
    return scored[:limit]


def wait_until_counted(db, seller_id, version, probe, expected, timeout_s=90) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if count(db, seller_id, version, probe, expected) >= expected:
                return
        except Exception:  # an index still building
            pass
        time.sleep(1)
    raise TimeoutError(f"vectors for version {version} not searchable after {timeout_s}s")

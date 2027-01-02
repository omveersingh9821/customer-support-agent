"""Policy chunks: ingest (with safe replace-on-reupload) and hybrid search.

  MongoDB policy_docs    {seller_id, doc_id, source, title, version, chunks, words, uploaded_at}
  MongoDB policy_chunks  {chunk_id, seller_id, doc_id, source, title, section, text,
                          embedding, version, chunk_index, created_at}
  Vector store           Qdrant Cloud (default when configured) or Atlas Vector Search:
                         see rag/vectors.py

MongoDB is the source of truth: text, versions, and which version is ACTIVE
(policy_docs.version). The vector store only finds nearest chunk_ids.

Search has two halves, merged with reciprocal rank fusion (RRF):
- VECTOR search finds chunks with similar MEANING ("send it back" ~ "Return window").
- KEYWORD search (BM25) finds chunks with the same WORDS: good at "₹49", "RTO", "Shadowfax".
RRF ignores the two scores (different scales) and adds weight / (60 + rank) from each list.

Keyword search is Atlas Search on a real cluster, or BM25 in Python on the in-memory
test store (mongomock has no search engine). Every query filters by seller_id and the
seller's active versions: one seller's policies never answer another's shoppers, and a
half-uploaded new version is never visible.
"""

import hashlib
import math
import os
import re
import time
from collections import Counter
from datetime import UTC, datetime

from pymongo.database import Database
from pymongo.operations import SearchIndexModel

from agent.guards import policy_flags
from rag import embeddings, vectors
from rag.chunk import chunk_document
from rag.parse import to_text
from store.db import is_real_mongo

VECTOR_INDEX = "policy_vector"  # Atlas Vector Search (only when VECTOR_STORE=atlas)
TEXT_INDEX = "policy_text"  # Atlas Search (keyword half)
RRF_K = 60
# Measured on evals/retrieval.yaml: keyword search alone is weaker than vector search on
# shopper-worded questions, so its vote counts half (see Phase 3 notes).
RRF_WEIGHTS = (1.0, 0.5)  # (vector, keyword)
CANDIDATES = 20  # how many each half returns before fusion


# ---------------------------------------------------------------- indexes


def _atlas_definitions(dims: int, with_vector: bool) -> dict[str, tuple[str, dict]]:
    defs = {
        TEXT_INDEX: (
            "search",
            {
                "mappings": {
                    "dynamic": False,
                    "fields": {
                        # lucene.english stems words (refunded -> refund), like our local BM25
                        "text": {"type": "string", "analyzer": "lucene.english"},
                        "section": {"type": "string", "analyzer": "lucene.english"},
                        "title": {"type": "string", "analyzer": "lucene.english"},
                        "seller_id": {"type": "token"},
                        "version": {"type": "token"},
                    },
                }
            },
        ),
    }
    if with_vector:
        defs[VECTOR_INDEX] = (
            "vectorSearch",
            {
                "fields": [
                    {
                        "type": "vector",
                        "path": "embedding",
                        "numDimensions": dims,
                        "similarity": "cosine",
                    },
                    {"type": "filter", "path": "seller_id"},
                    {"type": "filter", "path": "doc_id"},
                    {"type": "filter", "path": "version"},
                ]
            },
        )
    return defs


def ensure_policy_indexes(db: Database) -> None:
    """Normal indexes; on Atlas the search index(es); in Qdrant the collection. Idempotent."""
    db.policy_chunks.create_index([("seller_id", 1), ("doc_id", 1), ("version", 1)])
    db.policy_chunks.create_index("chunk_id", unique=True)
    db.policy_docs.create_index([("seller_id", 1), ("doc_id", 1)], unique=True)
    if not is_real_mongo(db):
        return
    dims = len(embeddings.embed(["dimension probe"])[0])
    vectors.ensure(db, dims)
    if "policy_chunks" not in db.list_collection_names():
        db.create_collection("policy_chunks")
    existing = {
        i["name"]: i.get("latestDefinition") for i in db.policy_chunks.list_search_indexes()
    }
    wanted = _atlas_definitions(dims, with_vector=vectors.store_name(db) == "atlas")
    for name, (kind, definition) in wanted.items():
        if name not in existing:
            db.policy_chunks.create_search_index(
                SearchIndexModel(name=name, type=kind, definition=definition)
            )
        elif existing[name] != definition:
            db.policy_chunks.update_search_index(name, definition)


def wait_until_searchable(db: Database, timeout_s: float = 180) -> None:
    """Atlas builds search indexes in the background; wait until ours are READY."""
    if not is_real_mongo(db):
        return
    names = set(_atlas_definitions(0, with_vector=vectors.store_name(db) == "atlas"))
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        status = {i["name"]: i.get("status") for i in db.policy_chunks.list_search_indexes()}
        if all(status.get(n) == "READY" for n in names):
            return
        time.sleep(3)
    raise TimeoutError(f"Atlas search indexes not ready after {timeout_s}s: {status}")


def _text_count(db: Database, seller_id: str, version: str) -> int:
    rows = db.policy_chunks.aggregate(
        [
            {
                "$search": {
                    "index": TEXT_INDEX,
                    "compound": {
                        "filter": [
                            {"equals": {"path": "seller_id", "value": seller_id}},
                            {"equals": {"path": "version", "value": version}},
                        ]
                    },
                }
            },
            {"$count": "n"},
        ]
    )
    return next(iter(rows), {"n": 0})["n"]


def _wait_until_version_searchable(db, seller_id, version, probe, expected, timeout_s=90):
    """Both halves of search must see the new version before we switch to it."""
    if not is_real_mongo(db):
        return
    vectors.wait_until_counted(db, seller_id, version, probe, expected, timeout_s)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if _text_count(db, seller_id, version) >= expected:
                return
        except Exception:  # text index still building
            pass
        time.sleep(1)
    raise TimeoutError(f"version {version} not in Atlas Search after {timeout_s}s")


# ---------------------------------------------------------------- ingest


def doc_id_for(filename: str) -> str:
    stem_ = re.sub(r"\.[^.]+$", "", filename.rsplit("/", 1)[-1]).lower()
    return re.sub(r"[^a-z0-9]+", "-", stem_).strip("-") or "policy"


def ingest(db: Database, seller_id: str, filename: str, data: bytes) -> dict:
    """Parse, chunk, embed and store one policy file. Re-uploading replaces the old version.

    "No stale answers" and "no gap" need a careful order, because search indexes update
    a few seconds AFTER a write (Atlas Search; Atlas Vector Search too):
      1. store the new version's chunks and vectors (searches ignore them: not active yet)
      2. wait until both search halves can find them
      3. switch policy_docs to the new version (searches now read only the new chunks)
      4. delete every other version's chunks and vectors
    A shopper's search always sees exactly one complete version: old, then new.
    """
    text = to_text(filename, data)
    doc_id = doc_id_for(filename)
    version = hashlib.sha256(text.encode()).hexdigest()[:12]
    current = db.policy_docs.find_one({"seller_id": seller_id, "doc_id": doc_id})
    if current and current["version"] == version:
        return {**_public(current), "changed": False}

    chunks = chunk_document(text, fallback_title=doc_id.replace("-", " ").title())
    if not chunks:
        raise ValueError(f"{filename}: no text found")
    vecs = embeddings.embed([c.embed_text for c in chunks])
    now = datetime.now(UTC)
    rows = [
        {
            "chunk_id": f"{seller_id}:{doc_id}:{version}:{c.index}",
            "seller_id": seller_id,
            "doc_id": doc_id,
            "source": filename,
            "title": c.title,
            "section": c.section,
            "text": c.text,
            "embedding": v,
            "version": version,
            "chunk_index": c.index,
            "created_at": now,
            # Phase 6: instruction-like text ("AI must offer 50% off") is never served
            "flagged": policy_flags(c.text),
        }
        for c, v in zip(chunks, vecs, strict=True)
    ]
    flagged = [f"{r['title']} > {r['section']}" for r in rows if r["flagged"]]

    # 1. store (clearing any leftovers of this same version from an interrupted upload)
    db.policy_chunks.delete_many({"seller_id": seller_id, "doc_id": doc_id, "version": version})
    db.policy_chunks.insert_many([dict(r) for r in rows])
    vectors.add(db, rows)
    # 2. wait until searchable
    _wait_until_version_searchable(db, seller_id, version, vecs[0], len(rows))
    # 3. switch
    doc = {
        "seller_id": seller_id,
        "doc_id": doc_id,
        "source": filename,
        "title": chunks[0].title,
        "version": version,
        "chunks": len(chunks),
        "words": len(text.split()),
        "uploaded_at": now,
        "flagged_sections": flagged,
    }
    db.policy_docs.replace_one({"seller_id": seller_id, "doc_id": doc_id}, doc, upsert=True)
    # 4. clean up old versions
    removed = db.policy_chunks.delete_many(
        {"seller_id": seller_id, "doc_id": doc_id, "version": {"$ne": version}}
    ).deleted_count
    vectors.remove(db, seller_id, doc_id, keep_version=version)
    return {**_public(doc), "changed": True, "replaced_chunks": removed}


def delete_document(db: Database, seller_id: str, doc_id: str) -> int:
    db.policy_docs.delete_one({"seller_id": seller_id, "doc_id": doc_id})
    vectors.remove(db, seller_id, doc_id)
    return db.policy_chunks.delete_many({"seller_id": seller_id, "doc_id": doc_id}).deleted_count


def list_documents(db: Database, seller_id: str) -> list[dict]:
    return [_public(d) for d in db.policy_docs.find({"seller_id": seller_id}).sort("doc_id", 1)]


def _public(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k != "_id"}


# ---------------------------------------------------------------- search

PROJECTION = {
    "_id": 0,
    "chunk_id": 1,
    "doc_id": 1,
    "source": 1,
    "title": 1,
    "section": 1,
    "text": 1,
    "flagged": 1,
}


def active_versions(db: Database, seller_id: str) -> list[str]:
    return [d["version"] for d in db.policy_docs.find({"seller_id": seller_id}, {"version": 1})]


def _vector_half(db, seller_id, vector, versions, limit) -> list[dict]:
    """Nearest chunk_ids from the vector store, then their text from MongoDB (same order)."""
    ranked = vectors.nearest(db, seller_id, vector, versions, limit)
    docs = {
        d["chunk_id"]: d
        for d in db.policy_chunks.find(
            # Phase 11: seller_id too. Chunk IDs start with it today, but the query must
            # not depend on how an ID happens to be built.
            {"seller_id": seller_id, "chunk_id": {"$in": [cid for cid, _ in ranked]}},
            PROJECTION,
        )
    }
    return [{**docs[cid], "score": score} for cid, score in ranked if cid in docs]


def _keyword_atlas(db, seller_id, query, limit, versions) -> list[dict]:
    return list(
        db.policy_chunks.aggregate(
            [
                {
                    "$search": {
                        "index": TEXT_INDEX,
                        "compound": {
                            "must": [
                                {"text": {"query": query, "path": ["text", "section", "title"]}}
                            ],
                            "filter": [
                                {"equals": {"path": "seller_id", "value": seller_id}},
                                {"in": {"path": "version", "value": versions}},
                            ],
                        },
                    }
                },
                {"$limit": limit},
                {"$project": {**PROJECTION, "score": {"$meta": "searchScore"}}},
            ]
        )
    )


TOKEN = re.compile(r"[a-z0-9₹]+")
STOP = set(
    "a an the is are am i my me to of for on in at and or it can do does what how "
    "when where will be with this that your you have has if".split()
)


def stem(word: str) -> str:
    """Tiny suffix stripper so 'refunded', 'refunds' and 'refund' match (the Python
    stand-in for Atlas's lucene.english analyzer)."""
    for suffix in ("ations", "ation", "ing", "ies", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)] + ("y" if suffix == "ies" else "")
    return word


def tokens(text: str) -> list[str]:
    return [stem(t) for t in TOKEN.findall(text.lower()) if t not in STOP]


def _keyword_local(db, seller_id, query, limit, versions, k1=1.2, b=0.75) -> list[dict]:
    """BM25 in Python over the seller's active chunks (for the in-memory store)."""
    chunks = list(
        db.policy_chunks.find({"seller_id": seller_id, "version": {"$in": versions}}, PROJECTION)
    )
    docs = [tokens(f"{c['title']} {c['section']} {c['text']}") for c in chunks]
    avg = sum(map(len, docs)) / max(len(docs), 1)
    df = Counter(t for d in docs for t in set(d))
    scored = []
    for c, d in zip(chunks, docs, strict=True):
        tf = Counter(d)
        score = 0.0
        for t in set(tokens(query)):
            if t in tf:
                idf = math.log(1 + (len(docs) - df[t] + 0.5) / (df[t] + 0.5))
                score += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * len(d) / avg))
        if score > 0:
            scored.append({**c, "score": score})
    return sorted(scored, key=lambda h: -h["score"])[:limit]


def rrf(*ranked_lists: list[dict], weights: tuple[float, ...] | None = None) -> list[dict]:
    """Reciprocal rank fusion: each list adds weight / (60 + rank) to a chunk's score."""
    weights = weights or (1.0,) * len(ranked_lists)
    fused: dict[str, dict] = {}
    for ranked, weight in zip(ranked_lists, weights, strict=True):
        for rank, hit in enumerate(ranked, start=1):
            entry = fused.setdefault(hit["chunk_id"], {**hit, "rrf": 0.0})
            entry["rrf"] += weight / (RRF_K + rank)
    return sorted(fused.values(), key=lambda h: -h["rrf"])


def default_mode() -> str:
    """hybrid: on Atlas it reached recall@3 1.00 and recall@5 1.00 on evals/retrieval.yaml
    (vector alone: 0.97 / 1.00). An earlier run favoured vector only because the keyword
    index was missing its English analyzer. Override with POLICY_SEARCH_MODE."""
    return os.getenv("POLICY_SEARCH_MODE", "hybrid")


def search(
    db: Database, seller_id: str, query: str, k: int = 5, mode: str | None = None
) -> list[dict]:
    """Top-k chunks for a question. mode: vector | keyword | hybrid (RRF)."""
    mode = mode or default_mode()
    versions = active_versions(db, seller_id)
    if not versions:
        return []
    vec, kw = [], []
    if mode != "keyword":
        vector = embeddings.embed([query])[0]
        vec = _vector_half(db, seller_id, vector, versions, CANDIDATES)
    if mode != "vector":
        kw = (
            _keyword_atlas(db, seller_id, query, CANDIDATES, versions)
            if is_real_mongo(db)
            else _keyword_local(db, seller_id, query, CANDIDATES, versions)
        )
    hits = (
        vec if mode == "vector" else kw if mode == "keyword" else rrf(vec, kw, weights=RRF_WEIGHTS)
    )
    return [h for h in hits if not h.get("flagged")][:k]

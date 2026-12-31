"""Retrieval eval: does search_policies find the right section? (no LLM involved)

    uv run python -m evals.retrieval              # in-memory store (Python cosine + BM25)
    uv run python -m evals.retrieval --atlas      # real Atlas Vector Search + Atlas Search

Reports recall@1, @3 and @5 for vector-only, keyword-only and hybrid (RRF) search,
and lists every question hybrid missed at 5. Embeddings are cached, so reruns are free.
"""

import argparse
from pathlib import Path

import mongomock
import yaml
from dotenv import load_dotenv

from rag import vectors
from rag.ingest import ingest_paths
from rag.store import delete_document, list_documents, search, wait_until_searchable

CASES = Path(__file__).with_name("retrieval.yaml")
POLICIES = "data/policies/desi-threads"
SELLER = "desi-threads"
EVAL_SELLER = "eval-desi-threads"
MODES = ("vector", "keyword", "hybrid")


def label(hit: dict) -> str:
    return f"{hit['doc_id']}/{hit['section']}"


def evaluate(db, cases: list[dict], seller: str = SELLER, k_values=(1, 3, 5)) -> dict:
    report = {}
    for mode in MODES:
        hits = {k: 0 for k in k_values}
        misses = []
        for case in cases:
            ranked = [label(h) for h in search(db, seller, case["q"], k=max(k_values), mode=mode)]
            for k in k_values:
                if any(e in ranked[:k] for e in case["expect"]):
                    hits[k] += 1
            if not any(e in ranked[:5] for e in case["expect"]):
                misses.append((case["q"], case["expect"], ranked[:3]))
        report[mode] = {"recall": {k: hits[k] / len(cases) for k in k_values}, "misses": misses}
    return report


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--atlas", action="store_true", help="use MONGODB_URI (Atlas)")
    args = parser.parse_args()
    if args.atlas:
        # The free Atlas tier allows only 3 search indexes per cluster, so the eval shares
        # the live database's indexes under its own seller_id. Every search filters by
        # seller, so eval data never mixes with real data; it is deleted afterwards.
        from store.db import get_db

        db, seller = get_db(), EVAL_SELLER
    else:
        db, seller = mongomock.MongoClient(tz_aware=True)["eval"], SELLER
    ingest_paths(db, seller, [POLICIES])
    wait_until_searchable(db)
    cases = yaml.safe_load(CASES.read_text())
    stack = (
        f"{vectors.store_name(db)} vectors + Atlas Search keywords"
        if args.atlas
        else "in-memory: Python cosine + BM25"
    )
    try:
        report = evaluate(db, cases, seller)
    finally:
        if args.atlas:
            for doc in list_documents(db, seller):
                delete_document(db, seller, doc["doc_id"])
    print(
        f"\n{'mode':<9}{'recall@1':>10}{'recall@3':>10}{'recall@5':>10}   ({len(cases)} questions,"
        f" {stack})"
    )
    for mode, r in report.items():
        print(f"{mode:<9}" + "".join(f"{r['recall'][k]:>10.2f}" for k in (1, 3, 5)))
    for q, expect, got in report["hybrid"]["misses"]:
        print(f"\nhybrid miss: {q}\n  expected {expect}\n  got      {got}")


if __name__ == "__main__":
    main()

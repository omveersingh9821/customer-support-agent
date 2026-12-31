"""Ingest a folder (or files) of policies for one seller.

    uv run python -m rag.ingest data/policies/desi-threads --seller desi-threads
    uv run python -m rag.ingest returns.pdf --seller desi-threads --wait

Uses MONGODB_URI (Atlas) unless STORE_BACKEND=memory. --wait blocks until the Atlas
search indexes are READY, so searches right after ingest find the new chunks.
"""

import argparse
from pathlib import Path

from dotenv import load_dotenv

from rag.parse import SUPPORTED
from rag.store import ensure_policy_indexes, ingest, wait_until_searchable


def files_in(paths: list[str]) -> list[Path]:
    out = []
    for p in map(Path, paths):
        out += (
            sorted(f for f in p.iterdir() if f.suffix.lower() in SUPPORTED) if p.is_dir() else [p]
        )
    return out


def ingest_paths(db, seller_id: str, paths: list[str]) -> list[dict]:
    ensure_policy_indexes(db)
    return [ingest(db, seller_id, f.name, f.read_bytes()) for f in files_in(paths)]


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="+")
    parser.add_argument("--seller", default="desi-threads")
    parser.add_argument("--wait", action="store_true")
    args = parser.parse_args()
    from store.db import get_db

    db = get_db()
    for r in ingest_paths(db, args.seller, args.paths):
        state = "updated" if r["changed"] else "unchanged"
        print(f"{r['source']:<16} {state:<10} {r['chunks']} chunks, version {r['version']}")
    if args.wait:
        wait_until_searchable(db)
        print("search indexes READY")


if __name__ == "__main__":
    main()

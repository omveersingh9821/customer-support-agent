"""Per-seller bearer tokens for MCP servers served over HTTP.

Each token belongs to ONE seller and ONE server ("store" or "courier"). We store only
its SHA-256, so a database leak doesn't leak usable tokens. The server never takes a
seller_id argument: the seller comes from the token, so seller A's token can only
ever read seller A's data, whatever the caller sends.

    uv run python -m connectors.auth issue desi-threads store     # prints the token once
    uv run python -m connectors.auth revoke desi-threads store
"""

import argparse
import hashlib
import secrets
from datetime import UTC, datetime

import anyio
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from pymongo.database import Database


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(db: Database, seller_id: str, server: str, label: str = "") -> str:
    token = "sst_" + secrets.token_urlsafe(32)
    db.mcp_tokens.insert_one(
        {
            "token_sha256": _hash(token),
            "seller_id": seller_id,
            "server": server,
            "label": label,
            "created_at": datetime.now(UTC),
        }
    )
    return token


def revoke_tokens(db: Database, seller_id: str, server: str) -> int:
    return db.mcp_tokens.delete_many({"seller_id": seller_id, "server": server}).deleted_count


class MongoTokenVerifier:
    """MCP TokenVerifier: token -> AccessToken(client_id=seller_id), only for this server."""

    def __init__(self, db: Database, server: str):
        self.db, self.server = db, server

    async def verify_token(self, token: str) -> AccessToken | None:
        doc = await anyio.to_thread.run_sync(
            lambda: self.db.mcp_tokens.find_one({"token_sha256": _hash(token)})
        )
        if not doc or doc["server"] != self.server:
            return None
        return AccessToken(token=token, client_id=doc["seller_id"], scopes=[self.server])


def current_seller(default: str | None) -> str:
    """The seller this request acts for: from the bearer token over HTTP, else the fixed
    seller of an in-process or stdio server (one process per seller)."""
    token = get_access_token()
    if token is not None:
        return token.client_id
    if default:
        return default
    raise PermissionError("No seller: this server needs a bearer token.")


def main() -> None:
    from dotenv import load_dotenv

    from store.db import get_db

    load_dotenv(".env")
    p = argparse.ArgumentParser(description="Issue or revoke MCP server tokens for a seller")
    p.add_argument("action", choices=["issue", "revoke"])
    p.add_argument("seller_id")
    p.add_argument("server", choices=["store", "courier"])
    a = p.parse_args()
    db = get_db()
    if a.action == "issue":
        print(issue_token(db, a.seller_id, a.server))
        print("Shown once. Put it in .env and reference it from the seller's mcp config.")
    else:
        print(f"revoked {revoke_tokens(db, a.seller_id, a.server)} token(s)")


if __name__ == "__main__":
    main()

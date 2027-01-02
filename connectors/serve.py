"""Run an MCP server.

    # Production shape: one multi-tenant server per role, over streamable HTTP.
    # The seller comes from the bearer token (issue one with connectors.auth).
    uv run python -m connectors.serve store   --port 8101
    uv run python -m connectors.serve courier --port 8102

    # Local shape: one seller, over stdio (Claude Desktop / Claude Code / MCP Inspector).
    uv run python -m connectors.serve store --stdio --seller desi-threads

Both read the live MongoDB from .env (MONGODB_URI).
"""

import argparse

from dotenv import load_dotenv


def build(role: str, db, seller: str | None = None, **server_kwargs):
    if role == "store":
        from connectors.store_server import backend_from_config, build_store_server

        return build_store_server(
            lambda s: backend_from_config(db, s), default_seller=seller, **server_kwargs
        )
    from connectors.courier import FakeCourierBackend, build_courier_server

    return build_courier_server(
        lambda s: FakeCourierBackend(db, s), default_seller=seller, **server_kwargs
    )


def http_app(role: str, db, port: int):
    """The streamable HTTP app with bearer-token auth (used by the CLI and the tests)."""
    from mcp.server.auth.settings import AuthSettings

    from connectors.auth import MongoTokenVerifier

    base = f"http://127.0.0.1:{port}"
    server = build(
        role,
        db,
        auth=AuthSettings(
            issuer_url=base,
            resource_server_url=f"{base}/mcp",
            # Our verifier checks the token's server ("store"/"courier") itself: a courier
            # token is refused by the store server.
            validate_token_resource=False,
        ),
        token_verifier=MongoTokenVerifier(db, role),
    )
    return server, server.streamable_http_app()


def main() -> None:
    load_dotenv(".env")
    p = argparse.ArgumentParser(description="Run the store or courier MCP server")
    p.add_argument("role", choices=["store", "courier"])
    p.add_argument("--stdio", action="store_true", help="serve one seller over stdio")
    p.add_argument("--seller", help="seller_id (required with --stdio)")
    p.add_argument("--port", type=int, default=8101)
    a = p.parse_args()

    from store.db import get_db

    db = get_db()
    if a.stdio:
        if not a.seller:
            p.error("--stdio needs --seller")
        build(a.role, db, seller=a.seller).run("stdio")
        return
    import uvicorn

    _, app = http_app(a.role, db, a.port)
    print(f"{a.role} MCP server on http://127.0.0.1:{a.port}/mcp (bearer token required)")
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()

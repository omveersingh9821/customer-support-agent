"""The agent as an MCP HOST: connect to each seller's MCP servers, list their tools at
runtime, and route the model's tool calls to them.

    seller config (sellers.mcp)       how to reach each server (default: in process)
        {"store":   {"transport": "inproc"},
         "courier": {"transport": "http", "url": "http://127.0.0.1:8102/mcp",
                     "token_env": "DESI_COURIER_MCP_TOKEN"}}

Transports:
    inproc  the server object runs inside this process (tests, evals, local dev)
    http    streamable HTTP with a per-seller bearer token (production)
    stdio   the server runs as a subprocess, for one seller (local tools, Claude Desktop)

The MCP SDK is async and our agent loop is a plain generator, so a small BRIDGE runs
one asyncio event loop in a background thread. Each connection lives in its own task
on that loop (the SDK needs open and close in the same task); calls hop over with
`asyncio.run_coroutine_threadsafe`.
"""

import asyncio
import copy
import json
import os
import threading
from dataclasses import dataclass, field

import httpx2
from mcp import Client, StdioServerParameters
from pymongo.database import Database

POLICY = "support/policy"
DEFAULT_SPECS = {"store": {"transport": "inproc"}, "courier": {"transport": "inproc"}}
SERVER_ORDER = ("store", "courier")
CALL_TIMEOUT_S = 30


class MCPUnavailable(Exception):
    """A server could not be reached: the caller turns this into a tool error."""


# ---------------------------------------------------------------- async bridge


class _Bridge:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, name="mcp-bridge", daemon=True).start()

    def run(self, coro, timeout: float = CALL_TIMEOUT_S):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)


_bridge: _Bridge | None = None
_bridge_lock = threading.Lock()


def bridge() -> _Bridge:
    global _bridge
    with _bridge_lock:
        if _bridge is None:
            _bridge = _Bridge()
        return _bridge


# ---------------------------------------------------------------- one server connection


class _BearerAuth(httpx2.Auth):
    def __init__(self, token: str):
        self.token = token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


class Connection:
    def __init__(self, role: str, target, auth=None):
        self.role, self.target, self.auth = role, target, auth
        self.client: Client | None = None
        self.tools: list = []
        self._stop: asyncio.Event | None = None
        self._task = None

    async def _keeper(self, ready: asyncio.Future):
        self._stop = asyncio.Event()
        try:
            kwargs = {"auth": self.auth} if self.auth else {}
            async with Client(self.target, read_timeout_seconds=CALL_TIMEOUT_S, **kwargs) as c:
                self.client = c
                self.tools = (await c.list_tools()).tools  # DISCOVERY: nothing hard-coded
                ready.set_result(True)
                await self._stop.wait()
        except BaseException as e:  # noqa: BLE001 - report any connect failure to the caller
            if not ready.done():
                ready.set_exception(MCPUnavailable(f"{self.role} server: {e!r}"[:300]))
        finally:
            self.client = None

    def open(self):
        async def start():
            ready = asyncio.get_running_loop().create_future()
            self._task = asyncio.create_task(self._keeper(ready))
            await ready

        bridge().run(start())

    def call(self, name: str, args: dict):
        if self.client is None:
            raise MCPUnavailable(f"{self.role} server is not connected")
        return bridge().run(self.client.call_tool(name, args))

    def close(self):
        if self._stop is not None:
            bridge().loop.call_soon_threadsafe(self._stop.set)


# ---------------------------------------------------------------- per-seller tool catalog


@dataclass
class RemoteTool:
    name: str
    definition: dict  # what the MODEL sees (host args removed)
    policy: dict
    conn: Connection


@dataclass
class SellerTools:
    seller_id: str
    connections: list[Connection]
    tools: dict[str, RemoteTool] = field(default_factory=dict)

    def call(self, name: str, args: dict) -> tuple[dict, bool]:
        """Call a server tool. Returns (result_dict, is_error)."""
        result = self.tools[name].conn.call(name, args)
        text = "".join(getattr(b, "text", "") for b in result.content)
        if result.structured_content is not None:
            data = result.structured_content
        else:
            try:
                data = json.loads(text)
            except ValueError:
                bad_input = "validation error" in text or "rejected arguments" in text
                data = {
                    "error": "invalid_input" if bad_input else "tool_failed",
                    "message": text[:300] or "The tool failed.",
                    "next_step": "Fix the input and call the tool again."
                    if bad_input
                    else "Say you can't look this up right now; offer a support agent.",
                }
        if not isinstance(data, dict):
            data = {"result": data}
        return data, bool(result.is_error) or "error" in data


def model_schema(input_schema: dict, hidden: set[str]) -> dict:
    """The server's JSON schema, minus host-filled args, tidied for the model."""
    props = {}
    for key, spec in (input_schema.get("properties") or {}).items():
        if key in hidden:
            continue
        spec = copy.deepcopy(spec)
        spec.pop("title", None)
        if "anyOf" in spec:  # Optional[str] -> plain string; optional = not in required
            spec.update(next(s for s in spec.pop("anyOf") if s.get("type") != "null"))
        spec.pop("default", None)
        props[key] = spec
    return {
        "type": "object",
        "properties": props,
        "required": [r for r in input_schema.get("required", []) if r not in hidden],
        "additionalProperties": False,
    }


def _target(db: Database, seller_id: str, role: str, spec: dict):
    transport = spec.get("transport", "inproc")
    if transport == "inproc":
        if role == "store":
            from connectors.store_server import backend_from_config, build_store_server

            return build_store_server(
                lambda s: backend_from_config(db, s), default_seller=seller_id
            ), None
        from connectors.courier import FakeCourierBackend, build_courier_server

        return build_courier_server(
            lambda s: FakeCourierBackend(db, s), default_seller=seller_id
        ), None
    if transport == "http":
        token = os.environ.get(spec.get("token_env", ""), "")
        if not token:
            raise MCPUnavailable(f"{role}: token env {spec.get('token_env')} is not set")
        return spec["url"], _BearerAuth(token)
    if transport == "stdio":
        return StdioServerParameters(
            command=spec.get("command", "uv"),
            args=spec.get("args")
            or ["run", "python", "-m", "connectors.serve", role, "--stdio", "--seller", seller_id],
            env={**os.environ, **(spec.get("env") or {})},
        ), None
    raise MCPUnavailable(f"{role}: unknown transport {transport}")


def _connect(db: Database, seller_id: str, specs: dict) -> SellerTools:
    conns, catalog = [], {}
    for role in SERVER_ORDER:
        if role not in specs:
            continue
        target, auth = _target(db, seller_id, role, specs[role])
        conn = Connection(role, target, auth)
        conn.open()
        conns.append(conn)
        for t in conn.tools:
            policy = (t.meta or {}).get(POLICY) or {}
            hidden = set(policy.get("host_args", []))
            catalog[t.name] = RemoteTool(
                t.name,
                {
                    "name": t.name,
                    "description": t.description or "",
                    "input_schema": model_schema(t.input_schema, hidden),
                },
                policy,
                conn,
            )
    return SellerTools(seller_id, conns, catalog)


_cache: dict[tuple, SellerTools] = {}
_cache_lock = threading.Lock()


def specs_for(db: Database, seller_id: str) -> dict:
    seller = db.sellers.find_one({"seller_id": seller_id}, {"mcp": 1}) or {}
    return seller.get("mcp") or DEFAULT_SPECS


def for_seller(db: Database, seller_id: str) -> SellerTools:
    """Connected tools for one seller (cached; reconnects when the config changes)."""
    specs = specs_for(db, seller_id)
    key = (id(db), seller_id, json.dumps(specs, sort_keys=True))
    with _cache_lock:
        if key not in _cache:
            _cache[key] = _connect(db, seller_id, specs)
        return _cache[key]


def release(db: Database | None = None) -> None:
    """Close connections (all, or those for one database: evals use a fresh one per case)."""
    with _cache_lock:
        for key in [k for k in _cache if db is None or k[0] == id(db)]:
            for conn in _cache.pop(key).connections:
                conn.close()

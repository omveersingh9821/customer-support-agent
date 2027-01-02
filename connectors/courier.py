"""MCP server "courier": live shipment tracking, built to survive a flaky third-party API.

Courier APIs are slow and sometimes down. Three standard defences, all here:

1. RETRY WITH BACKOFF: a timeout is retried after 0.2 s, then 0.4 s (plus random jitter
   so many clients don't retry in lockstep). Not retried: "AWB unknown" (retrying can't help).
2. CACHE: a successful answer is reused for 5 minutes. Tracking changes a few times a
   day, so asking again within minutes is wasted time and rate limit.
3. DEGRADE, DON'T FAIL: if every retry fails, answer with the last known status (from
   the cache, even if stale, or the aggregator's snapshot) and say so.

    get_tracking(awb) -> latest scan, ETA, days late  |  courier_unavailable + last_known

The agent host only lets the model pass an AWB that came out of this shopper's own
get_order result (`_meta` known_args), so the courier server never needs to know the
shopper. It is still multi-tenant: the seller comes from the token.
"""

import os
import random
import time
from collections.abc import Callable
from functools import partial
from typing import Annotated

import anyio
from mcp.server.mcpserver import MCPServer
from pydantic import Field
from pymongo.database import Database

from connectors.auth import current_seller
from connectors.common import drop_empty, error, fmt_date, relative, store_today
from store import courier as fake_api

POLICY = "support/policy"


class FakeCourierBackend:
    """Stands in for a courier aggregator API (Shiprocket, ClickPost and similar)."""

    def __init__(self, db: Database, seller_id: str):
        self.db, self.seller_id = db, seller_id

    def live(self, awb: str) -> dict | None:
        return fake_api.track(self.db, awb, self.seller_id)  # may raise CourierUnavailable

    def snapshot(self, awb: str) -> dict | None:
        return fake_api.last_known(self.db, awb, self.seller_id)


class TrackingCache:
    def __init__(self, ttl_s: float):
        self.ttl_s, self._items = ttl_s, {}

    def get(self, key, allow_stale=False):
        hit = self._items.get(key)
        if hit and (allow_stale or time.monotonic() - hit[0] < self.ttl_s):
            return hit[1]
        return None

    def put(self, key, value):
        self._items[key] = (time.monotonic(), value)


def _format_live(live: dict) -> dict:
    last = live["scans"][-1]
    late = bool(
        live["eta"] and live["status"] == "in_transit" and live["eta"].date() < store_today()
    )
    return drop_empty(
        {
            "awb": live["awb"],
            "courier": live["courier"],
            "status": live["status"],
            "last_scan": f"{last['event']}, {last['city']}, {fmt_date(last['at'])}",
            "eta": fmt_date(live["eta"]),
            "eta_relative": relative(live["eta"]),
            "is_late": late,
            "days_late": (store_today() - live["eta"].date()).days if late else None,
        }
    )


def build_courier_server(
    backend_for: Callable[[str], FakeCourierBackend],
    default_seller: str | None = None,
    retries: int | None = None,
    base_delay_s: float | None = None,
    cache_ttl_s: float = 300,
    **server_kwargs,
) -> MCPServer:
    retries = int(os.getenv("COURIER_RETRIES", "3")) if retries is None else retries
    base = float(os.getenv("COURIER_RETRY_BASE_S", "0.2")) if base_delay_s is None else base_delay_s
    cache = TrackingCache(cache_ttl_s)
    mcp = MCPServer("courier", instructions="Live courier tracking by AWB.", **server_kwargs)
    mcp.stats = {"live_calls": 0, "cache_hits": 0, "failures": 0}  # for tests and the console

    @mcp.tool(
        description="Get live courier tracking for a shipment by AWB: latest scan, city, ETA, "
        "days late. Call it after get_order when the order is shipped or out for delivery "
        "and the shopper wants to know where it is or when it will arrive.",
        meta={POLICY: {"requires_verification": True, "known_args": {"awb": "awb"}}},
    )
    async def get_tracking(
        awb: Annotated[
            str,
            Field(
                min_length=5,
                max_length=20,
                description="Courier tracking number (AWB) from get_order, like EK1234567890.",
            ),
        ],
    ) -> dict:
        seller = current_seller(default_seller)
        backend = await anyio.to_thread.run_sync(partial(backend_for, seller))
        awb = awb.strip().upper()
        key = (seller, awb)
        if (cached := cache.get(key)) is not None:
            mcp.stats["cache_hits"] += 1
            return cached
        for attempt in range(retries):
            try:
                mcp.stats["live_calls"] += 1
                live = await anyio.to_thread.run_sync(partial(backend.live, awb))
            except fake_api.CourierUnavailable:
                if attempt + 1 < retries:
                    await anyio.sleep(base * 2**attempt * (1 + random.random() / 2))
                continue
            if live is None:
                return error(
                    "awb_not_found",
                    f"No shipment {awb} with this courier account.",
                    "Call get_order first and use the awb it returns.",
                )
            result = _format_live(live)
            cache.put(key, result)
            return result

        mcp.stats["failures"] += 1
        stale = cache.get(key, allow_stale=True)
        snap = None if stale else await anyio.to_thread.run_sync(partial(backend.snapshot, awb))
        last_known = stale or (
            snap
            and drop_empty(
                {
                    "status": snap["status"],
                    "last_scan_city": snap["last_scan_city"],
                    "last_scan_on": fmt_date(snap["last_scan_at"]),
                    "eta": fmt_date(snap["eta"]),
                }
            )
        )
        courier_name = (snap or {}).get("courier") or "The courier's"
        return {
            **error(
                "courier_unavailable",
                f"{courier_name} tracking is not responding right now.",
                "Share the last known status below, say it may be a few hours old, "
                "and offer to check again later.",
            ),
            **({"last_known": last_known} if last_known else {}),
        }

    return mcp

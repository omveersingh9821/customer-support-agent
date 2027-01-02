"""Phase 4: the courier MCP server copes with a flaky third-party API."""

import asyncio

from mcp import Client

from connectors.courier import FakeCourierBackend, build_courier_server
from store.courier import CourierUnavailable

AWB = "EK1405126228"  # Priya's parcel, out for delivery


class Flaky(FakeCourierBackend):
    """Times out `fail` times, then works."""

    def __init__(self, db, seller, fail):
        super().__init__(db, seller)
        self.fail, self.calls = fail, 0

    def live(self, awb):
        self.calls += 1
        if self.calls <= self.fail:
            raise CourierUnavailable("timeout")
        return super().live(awb)


def track(server, awb=AWB):
    async def go():
        async with Client(server) as c:
            return (await c.call_tool("get_tracking", {"awb": awb})).content[0].text

    return asyncio.run(go())


def server_with(mongo_db, fail, **kw):
    backend = Flaky(mongo_db, "desi-threads", fail)
    server = build_courier_server(lambda s: backend, "desi-threads", base_delay_s=0, **kw)
    return server, backend


def test_a_timeout_is_retried_then_succeeds(mongo_db):
    server, backend = server_with(mongo_db, fail=2)
    assert "out_for_delivery" in track(server)
    assert backend.calls == 3


def test_second_question_within_minutes_is_served_from_cache(mongo_db):
    server, backend = server_with(mongo_db, fail=0)
    track(server)
    track(server)
    assert backend.calls == 1 and server.stats["cache_hits"] == 1


def test_all_retries_fail_gives_last_known_status(mongo_db):
    server, backend = server_with(mongo_db, fail=99)
    out = track(server)
    assert "courier_unavailable" in out and "last_known" in out and "Jaipur" in out
    assert backend.calls == 3  # gave up after 3 attempts, did not hang


def test_stale_cache_beats_nothing_when_the_courier_goes_down(mongo_db):
    server, backend = server_with(mongo_db, fail=0, cache_ttl_s=0)  # cache always "old"
    track(server)
    backend.fail, backend.calls = 99, 0
    out = track(server)
    assert "courier_unavailable" in out and "Out for delivery, Jaipur" in out


def test_unknown_awb_is_not_retried(mongo_db):
    server, backend = server_with(mongo_db, fail=0)
    assert "awb_not_found" in track(server, "EK0000000000") and backend.calls == 1


def test_courier_account_is_per_seller(mongo_db):
    # The same AWB through another seller's courier account is unknown.
    server = build_courier_server(lambda s: FakeCourierBackend(mongo_db, s), "kala-kosh")
    assert "awb_not_found" in track(server)

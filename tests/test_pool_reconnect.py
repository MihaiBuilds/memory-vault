"""
The pool serves a client soon after its database comes back, however long it
was gone.

The database is made to disappear and return with a small TCP forwarder that
sits in front of the test database: closing it refuses new connections and cuts
the open ones; opening it on the same port is "the database is back". Each case
is measured on the test's own clock, from the moment the forwarder opens again
to the moment the client has its answer.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress

import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

import memory_vault.models.db as db_module
from memory_vault.config import settings
from memory_vault.models.db import init_pool

SERVE_WITHIN_SECONDS = 2.5  # "about 2 s", with a little room for the test machine


class Forwarder:
    """Relay connections from a local port to the test database. Can be closed and reopened."""

    def __init__(self) -> None:
        upstream = conninfo_to_dict(settings.database_url)
        self._upstream = (upstream.get("host", "localhost"), int(upstream.get("port", 5432)))
        self.port = 0
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task] = set()

    @property
    def conninfo(self) -> str:
        return make_conninfo(settings.database_url, host="127.0.0.1", port=self.port, hostaddr="")

    async def open(self) -> None:
        self._server = await asyncio.start_server(
            self._relay, "127.0.0.1", self.port, reuse_address=True
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        """The database goes away: no new connections, and the open ones are cut."""
        if self._server is not None:
            self._server.close()
            self._server = None
        for writer in list(self._writers):
            writer.close()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._writers.clear()
        self._tasks.clear()

    async def _relay(self, client_reader, client_writer) -> None:
        self._writers.add(client_writer)
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            up_reader, up_writer = await asyncio.open_connection(*self._upstream)
        except OSError:
            client_writer.close()
            return
        self._writers.add(up_writer)

        async def pipe(reader, writer) -> None:
            try:
                while data := await reader.read(65536):
                    writer.write(data)
                    await writer.drain()
            except (OSError, asyncio.CancelledError):
                pass
            finally:
                writer.close()

        await asyncio.gather(pipe(client_reader, up_writer), pipe(up_reader, client_writer))


@pytest.fixture
async def forwarder():
    fwd = Forwarder()
    await fwd.open()
    yield fwd
    await fwd.close()


@pytest.fixture
def own_pool_slot(monkeypatch):
    """Take the shared pool out of the way for a test, and put it back after."""
    monkeypatch.setattr(db_module, "_pool", None)


async def _a_request(pool, results: dict) -> None:
    async with pool.connection(timeout=45) as conn:
        await conn.execute("SELECT 1")
    results["done"] = time.monotonic()


@pytest.mark.parametrize("down_seconds", [3, 10, 20])
async def test_an_app_that_starts_without_its_database_is_served_soon_after_it_returns(
    forwarder, own_pool_slot, down_seconds
):
    await forwarder.close()  # the database is down when the app starts
    starting = asyncio.create_task(init_pool(min_size=1, max_size=3, conninfo=forwarder.conninfo))
    try:
        await asyncio.sleep(down_seconds)
        await forwarder.open()
        back = time.monotonic()
        await asyncio.wait_for(starting, timeout=40)
        took = time.monotonic() - back
    finally:
        if not starting.done():
            starting.cancel()
            with suppress(BaseException):
                await starting
        await db_module.close_pool()

    assert took < SERVE_WITHIN_SECONDS, f"started {took:.1f} s after the database returned"


@pytest.mark.parametrize("down_seconds", [3, 10, 20])
async def test_a_request_that_waits_is_served_soon_after_the_database_returns(
    forwarder, own_pool_slot, down_seconds
):
    pool = await init_pool(min_size=1, max_size=3, conninfo=forwarder.conninfo)
    try:
        await pool.wait(timeout=10)
        await forwarder.close()  # the database restarts: open connections are cut
        results: dict = {}
        request = asyncio.create_task(_a_request(pool, results))
        await asyncio.sleep(down_seconds)
        await forwarder.open()
        back = time.monotonic()
        await asyncio.wait_for(request, timeout=40)
        took = results["done"] - back
    finally:
        await db_module.close_pool()

    assert took < SERVE_WITHIN_SECONDS, f"served {took:.1f} s after the database returned"


async def test_waiting_requests_are_all_served_in_the_order_they_came(forwarder, own_pool_slot):
    pool = await init_pool(min_size=1, max_size=1, conninfo=forwarder.conninfo)
    try:
        await pool.wait(timeout=10)
        await forwarder.close()
        order: list[int] = []

        async def request(n: int) -> None:
            async with pool.connection(timeout=45) as conn:
                await conn.execute("SELECT 1")
            order.append(n)

        tasks = []
        for n in range(4):
            tasks.append(asyncio.create_task(request(n)))
            await asyncio.sleep(0.4)
        await asyncio.sleep(8)  # long enough for several slices and a give-up
        await forwarder.open()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=30)
        in_use = pool.in_use
    finally:
        await db_module.close_pool()

    assert order == [0, 1, 2, 3]
    assert in_use == 0


async def test_a_wait_still_ends_at_the_callers_own_timeout(forwarder, own_pool_slot):
    pool = await init_pool(min_size=1, max_size=2, conninfo=forwarder.conninfo)
    try:
        await pool.wait(timeout=10)
        await forwarder.close()
        started = time.monotonic()
        with pytest.raises(db_module.PoolTimeout, match=r"couldn't get a connection after 3\.00"):
            async with pool.connection(timeout=3):
                pass
        took = time.monotonic() - started
        in_use = pool.in_use
    finally:
        await db_module.close_pool()

    assert 2.9 < took < 4.0, f"{took:.1f} s"
    assert in_use == 0


async def test_a_cancelled_wait_leaves_nothing_behind(forwarder, own_pool_slot):
    pool = await init_pool(min_size=1, max_size=2, conninfo=forwarder.conninfo)
    try:
        await pool.wait(timeout=10)
        await forwarder.close()

        async def request() -> None:
            async with pool.connection(timeout=45):
                pass

        task = asyncio.create_task(request())
        await asyncio.sleep(2.5)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await forwarder.open()
        async with pool.connection(timeout=10) as conn:  # the pool still works
            await conn.execute("SELECT 1")
        in_use = pool.in_use
        stats = pool.get_stats()
    finally:
        await db_module.close_pool()

    assert in_use == 0
    assert stats["pool_size"] <= 2


async def test_no_helper_runs_when_nobody_waits_and_none_is_left_after_close(
    forwarder, own_pool_slot
):
    def helpers() -> list:
        return [
            t
            for t in asyncio.all_tasks()
            if t.get_name() == "pool-reconnect-nudge" and not t.done()
        ]

    pool = await init_pool(min_size=1, max_size=2, conninfo=forwarder.conninfo)
    try:
        await pool.wait(timeout=10)
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")
        await asyncio.sleep(2.5)
        idle = len(helpers())

        await forwarder.close()
        waiting = asyncio.create_task(_a_request(pool, {}))
        await asyncio.sleep(1.5)
        while_waiting = len(helpers())
    finally:
        await db_module.close_pool()
    waiting.cancel()
    with suppress(BaseException):
        await waiting

    assert idle == 0
    assert while_waiting == 1
    assert helpers() == []


async def test_normal_requests_with_free_connections_cost_the_helper_nothing(
    forwarder, own_pool_slot
):
    from psycopg_pool import AsyncConnectionPool

    calls = 0
    original = AsyncConnectionPool.getconn

    async def counting(self, timeout=None):
        nonlocal calls
        calls += 1
        return await original(self, timeout)

    pool = await init_pool(min_size=2, max_size=4, conninfo=forwarder.conninfo)
    try:
        await pool.wait(timeout=10)
        size_before = pool.get_stats()["pool_size"]
        AsyncConnectionPool.getconn = counting

        async def one() -> None:
            async with pool.connection() as conn:
                await conn.execute("SELECT 1")

        for _ in range(3):
            await one()
        await asyncio.gather(one(), one())
        size_after = pool.get_stats()["pool_size"]
    finally:
        AsyncConnectionPool.getconn = original
        await db_module.close_pool()

    assert calls == 5  # one for each request, none for the helper
    assert size_after == size_before

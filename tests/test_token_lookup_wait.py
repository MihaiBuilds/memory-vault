"""
Waiting for a token lookup and waiting for a connection share one time limit.
"""

from __future__ import annotations

import asyncio
import contextlib
import time

import pytest
from psycopg_pool import PoolTimeout

from memory_vault.api import request_guard
from memory_vault.api.deps import TokenLookup, TokenStatus
from memory_vault.api.request_guard import RequestGuard

LIMIT = 0.4


async def _request(guard: RequestGuard) -> int:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/search",
        "headers": [(b"authorization", b"Bearer mv_" + b"a" * 43)],
        "client": ("127.0.0.1", 1),
    }
    status: list[int] = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        if message["type"] == "http.response.start":
            status.append(message["status"])

    await guard(scope, receive, send)
    return status[0]


async def _app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


class TestWithNoConnectionToGive:
    async def test_requests_that_wait_together_get_their_503_together(self, monkeypatch):
        async def no_connection(_token, timeout=None):
            # The pool's own limit applies when none is given.
            await asyncio.sleep(LIMIT if timeout is None else max(timeout, 0))
            raise PoolTimeout("no connection")

        monkeypatch.setattr(request_guard, "look_up_token", no_connection)
        monkeypatch.setattr(request_guard, "_LOOKUP_SECONDS", LIMIT, raising=False)
        guard = RequestGuard(_app, requests_per_minute=1_000)

        began = time.monotonic()
        answers = await asyncio.gather(*[_request(guard) for _ in range(12)])

        assert answers == [503] * 12
        assert time.monotonic() - began < LIMIT * 1.8

    async def test_the_pool_is_given_the_time_that_is_left(self, monkeypatch):
        given: list[float | None] = []

        async def slow(_token, timeout=None):
            given.append(timeout)
            await asyncio.sleep(0.1)
            return TokenLookup(TokenStatus.VALID, "id")

        monkeypatch.setattr(request_guard, "look_up_token", slow)
        monkeypatch.setattr(request_guard, "_LOOKUP_SECONDS", LIMIT, raising=False)
        guard = RequestGuard(_app, requests_per_minute=1_000)

        await asyncio.gather(*[_request(guard) for _ in range(8)])

        assert max(given[:4]) <= LIMIT
        assert all(0 < t < LIMIT - 0.05 for t in given[4:])


class TestWithAWorkingDatabase:
    async def test_at_most_four_lookups_run_at_once_and_all_are_answered(self, monkeypatch):
        running = 0
        most = 0

        async def count(_token, timeout=None):
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.01)
            running -= 1
            return TokenLookup(TokenStatus.VALID, "id")

        monkeypatch.setattr(request_guard, "look_up_token", count)
        guard = RequestGuard(_app, requests_per_minute=1_000)

        answers = await asyncio.gather(*[_request(guard) for _ in range(50)])

        assert answers == [200] * 50
        assert most == 4

    async def test_the_lookup_gives_up_when_the_pool_has_nothing_in_the_time_left(self):
        from memory_vault.api.deps import look_up_token
        from memory_vault.models.db import get_pool

        pool = await get_pool()
        held = []
        try:
            with contextlib.suppress(PoolTimeout):
                while True:  # until the pool has nothing left to give
                    held.append(await pool.getconn(timeout=0.5))
            began = time.monotonic()
            with pytest.raises(PoolTimeout):
                await look_up_token("mv_nothing", timeout=0.2)
            assert time.monotonic() - began < 5
        finally:
            for conn in held:
                await pool.putconn(conn)

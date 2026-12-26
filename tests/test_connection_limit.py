"""
A connection attempt that gets no answer is ended after 5 seconds per address.

The silent server accepts the TCP connection and then says nothing, so only the
client's own time limit can end the attempt.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from dataclasses import replace

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg_pool import PoolTimeout

import memory_vault.models.db as db_module
import memory_vault.scheduler.loop as loop_module
from memory_vault.config import settings


class SilentServer:
    def __init__(self) -> None:
        self.attempt_seconds: list[float] = []
        self.ended = asyncio.Event()
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _handle(self, reader, writer) -> None:
        self._writers.append(writer)
        began = time.monotonic()
        with suppress(OSError):
            while await reader.read(1024):
                pass
        self.attempt_seconds.append(time.monotonic() - began)
        self.ended.set()

    async def close(self) -> None:
        self._server.close()
        for writer in self._writers:
            writer.close()


@pytest.fixture
async def silent():
    server = SilentServer()
    await server.start()
    yield server
    await server.close()


@pytest.fixture(autouse=True)
def _no_limit_from_outside(monkeypatch):
    monkeypatch.delenv("PGCONNECT_TIMEOUT", raising=False)


def _to(server: SilentServer) -> str:
    # Without the request for TLS the silent server sees one plain attempt.
    return make_conninfo(
        settings.database_url, host="127.0.0.1", port=server.port, sslmode="disable"
    )


async def _first_pool_attempt(server: SilentServer, monkeypatch) -> float:
    monkeypatch.setattr(db_module, "_pool", None)
    starting = asyncio.create_task(
        db_module.init_pool(min_size=1, max_size=1, conninfo=_to(server))
    )
    try:
        await asyncio.wait_for(server.ended.wait(), timeout=9)
    finally:
        opened = db_module._pool
        starting.cancel()
        with suppress(asyncio.CancelledError):
            await starting
        if opened is not None:
            await opened.close()
    return server.attempt_seconds[0]


@pytest.mark.parametrize("setting", [None, ""], ids=["unset", "empty"])
async def test_the_pool_ends_a_silent_attempt_after_five_seconds(silent, monkeypatch, setting):
    if setting is not None:
        monkeypatch.setenv("PGCONNECT_TIMEOUT", setting)

    took = await _first_pool_attempt(silent, monkeypatch)

    assert 4.5 <= took < 6.5


async def test_pgconnect_timeout_still_wins(silent, monkeypatch):
    monkeypatch.setenv("PGCONNECT_TIMEOUT", "7")

    took = await _first_pool_attempt(silent, monkeypatch)

    assert 6.5 <= took < 8.5


async def test_the_schedulers_lock_connection_has_the_same_limit(silent, monkeypatch):
    monkeypatch.setattr(
        loop_module,
        "settings",
        replace(settings, db_host="127.0.0.1", db_port=silent.port),
    )
    began = time.monotonic()

    with pytest.raises(psycopg.OperationalError):
        await asyncio.wait_for(loop_module.acquire_lock(), timeout=9)

    assert 4.5 <= time.monotonic() - began < 6.5


async def test_a_silent_first_address_does_not_keep_a_good_second_one_waiting(silent, monkeypatch):
    monkeypatch.setattr(db_module, "_pool", None)
    both = make_conninfo(
        settings.database_url,
        host=f"127.0.0.1,{settings.db_host}",
        port=f"{silent.port},{settings.db_port}",
    )
    began = time.monotonic()

    opened = await asyncio.wait_for(
        db_module.init_pool(min_size=1, max_size=1, conninfo=both), timeout=9
    )
    try:
        assert time.monotonic() - began < 8
    finally:
        await opened.close()


async def test_closing_does_not_wait_out_an_attempt_that_is_still_running(silent, monkeypatch):
    """With a silent first address the pool can still be trying when a command is done."""
    monkeypatch.setattr(db_module, "_pool", None)
    pool = await db_module.init_pool(min_size=1, max_size=4)
    await pool.wait()
    pool.conninfo = _to(silent)
    held = []
    # Once nothing is free the pool starts one more, which gets no answer.
    with pytest.raises(PoolTimeout):
        while True:
            held.append(await pool.getconn(timeout=0.3))
    for connection in held:
        await pool.putconn(connection)
    began = time.monotonic()

    await db_module.close_pool()

    assert time.monotonic() - began < 2

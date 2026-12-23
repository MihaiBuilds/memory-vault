"""
How long the health check waits, and what it says when the app is only busy.

With the database down the check waited for the pool's full 30 seconds before
it said "degraded". It now answers within a few seconds. An app whose pool is
fully in use, with the database up, is busy, not down: the answer stays 200.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from httpx import ASGITransport, AsyncClient
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

import memory_vault.models.db as db_module
from memory_vault.models.db import init_pool

LIMIT_SECONDS = 5.0  # what the health answer may take when it has to check, without the cache


@pytest.fixture
async def own_pool(monkeypatch):
    """A pool of two connections to the test database, used in place of the shared one."""
    monkeypatch.setattr(db_module, "_pool", None)
    pool = await init_pool(min_size=1, max_size=2)
    yield pool
    await pool.close()
    monkeypatch.setattr(db_module, "_pool", None)


@pytest.fixture
async def pool_without_a_database(monkeypatch):
    """A pool whose database does not answer: nothing listens on that port."""
    pool = AsyncConnectionPool(
        conninfo="postgresql://nobody:x@127.0.0.1:1/none",
        min_size=1,
        max_size=2,
        open=False,
        kwargs={"row_factory": dict_row},
    )
    await pool.open()
    monkeypatch.setattr(db_module, "_pool", pool)
    yield pool
    await pool.close(timeout=1)
    monkeypatch.setattr(db_module, "_pool", None)


async def _get_health(app) -> tuple[int, dict, float]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        started = time.monotonic()
        r = await asyncio.wait_for(client.get("/api/health"), timeout=40)
        return r.status_code, r.json(), time.monotonic() - started


async def test_the_database_down_is_degraded_within_the_limit(app, pool_without_a_database):
    status, body, took = await _get_health(app)

    assert status == 503
    assert body["status"] == "degraded"
    assert body["database"] == "error"
    assert took < LIMIT_SECONDS, f"took {took:.1f} s"


async def test_a_busy_app_with_the_database_up_is_not_degraded(app, own_pool):
    async with own_pool.connection(), own_pool.connection():
        status, body, took = await _get_health(app)

    assert status == 200
    assert body["status"] == "ok"
    assert body["database"] == "connected"
    assert took < LIMIT_SECONDS, f"took {took:.1f} s"


async def test_the_answer_is_ok_with_free_connections(app, own_pool):
    status, body, took = await _get_health(app)

    assert (status, body["status"]) == (200, "ok")
    assert took < 1.0


async def test_the_check_reports_what_it_found(own_pool):
    from memory_vault.models.db import health_check

    free = await health_check()
    async with own_pool.connection(), own_pool.connection():
        busy = await health_check()

    assert free["status"] == "healthy"
    assert busy["status"] == "healthy"
    assert busy.get("busy") is True


async def test_the_check_names_the_database_down(pool_without_a_database):
    from memory_vault.models.db import health_check

    result = await health_check()

    assert result["status"] == "unhealthy"
    assert "error" in result


def test_the_limits_stay_inside_the_five_seconds():
    assert db_module.HEALTH_POOL_WAIT_SECONDS + db_module.HEALTH_PROBE_SECONDS < LIMIT_SECONDS

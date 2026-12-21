"""
The scheduler's statement timeout.

A scheduled operation that hangs would hold the loop forever, because the loop
runs due schedules one at a time. Every connection the `memory-vault scheduler`
command opens gets `statement_timeout`; the API, MCP and other CLI commands
keep the server default.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta

import pytest

import memory_vault.models.db as db_module
from memory_vault import cli
from memory_vault.models.db import execute_query, fetch_all, fetch_one
from memory_vault.scheduler import loop, operations
from memory_vault.scheduler.operations import Operation

NOW = datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)
PAST = NOW - timedelta(minutes=5)


@pytest.fixture(autouse=True)
async def _clean_schedules():
    await execute_query("DELETE FROM schedules")
    yield
    await execute_query("DELETE FROM schedules")


@pytest.fixture
async def scheduler_pool(monkeypatch):
    """A pool opened the way `memory-vault scheduler` opens it, with a short timeout."""
    monkeypatch.setattr(loop, "STATEMENT_TIMEOUT_MS", 300)
    monkeypatch.setattr(db_module, "_pool", None)
    pool = await db_module.init_pool(min_size=1, max_size=2, options=loop.connection_options())
    try:
        yield pool
    finally:
        await pool.close()


class TestTheValue:
    def test_the_timeout_is_ten_minutes(self):
        assert loop.STATEMENT_TIMEOUT_MS == 10 * 60 * 1000

    def test_it_is_passed_as_a_libpq_option(self):
        assert loop.connection_options() == "-c statement_timeout=600000"

    @pytest.mark.parametrize("bad", [0, -1, 1.5, "600000", None, True])
    def test_only_a_positive_integer_is_accepted(self, bad, monkeypatch):
        # 0 would turn the timeout off.
        monkeypatch.setattr(loop, "STATEMENT_TIMEOUT_MS", bad)
        with pytest.raises(ValueError):
            loop.connection_options()


class TestEveryConnectionTheSchedulerOpens:
    async def test_the_pooled_connections_have_it(self, scheduler_pool):
        row = await fetch_one("SHOW statement_timeout")

        assert row["statement_timeout"] == "300ms"

    async def test_the_lock_connection_has_it(self, monkeypatch):
        monkeypatch.setattr(loop, "STATEMENT_TIMEOUT_MS", 300)
        conn = await loop.acquire_lock()
        assert conn is not None
        try:
            cur = await conn.execute("SHOW statement_timeout")
            assert (await cur.fetchone())[0] == "300ms"
        finally:
            await conn.close()

    async def test_the_default_value_is_ten_minutes_on_both(self, monkeypatch):
        monkeypatch.setattr(db_module, "_pool", None)
        pool = await db_module.init_pool(min_size=1, max_size=1, options=loop.connection_options())
        try:
            async with pool.connection() as conn:
                cur = await conn.execute("SHOW statement_timeout")
                assert (await cur.fetchone())["statement_timeout"] == "10min"
        finally:
            await pool.close()
        conn = await loop.acquire_lock()
        try:
            cur = await conn.execute("SHOW statement_timeout")
            assert (await cur.fetchone())[0] == "10min"
        finally:
            await conn.close()

    async def test_the_scheduler_command_opens_its_pool_with_the_option(self, monkeypatch):
        seen = {}

        async def fake_init_pool(*args, **kwargs):
            seen.update(kwargs)

        async def fake_run():
            return 0

        async def fake_close():
            return None

        monkeypatch.setattr(db_module, "init_pool", fake_init_pool)
        monkeypatch.setattr(db_module, "close_pool", fake_close)
        monkeypatch.setattr(loop, "run_scheduler", fake_run)

        assert await cli._cmd_scheduler() == 0
        assert seen == {"options": "-c statement_timeout=600000"}


class TestOtherConnectionsKeepTheServerDefault:
    async def test_a_normal_pool_has_no_timeout(self, monkeypatch):
        monkeypatch.setattr(db_module, "_pool", None)
        pool = await db_module.init_pool(min_size=1, max_size=1)
        try:
            async with pool.connection() as conn:
                cur = await conn.execute("SHOW statement_timeout")
                assert (await cur.fetchone())["statement_timeout"] == "0"
        finally:
            await pool.close()

    def test_no_other_command_passes_options(self):
        source = inspect.getsource(cli)
        assert source.count("options=") == 1, "only the scheduler command sets connection options"


class TestAHungOperation:
    async def test_it_fails_and_the_next_schedule_still_runs(
        self, scheduler_pool, monkeypatch, caplog
    ):
        ran = []

        async def hang(arguments):
            # Longer than the 300 ms timeout; the server cancels it.
            await fetch_all("SELECT pg_sleep(30)")

        async def fine(arguments):
            ran.append(arguments)
            return {"success": True}

        original = operations.OPERATIONS["warm-index"]
        monkeypatch.setitem(operations.OPERATIONS, "warm-index", Operation(original.check, hang))
        original = operations.OPERATIONS["purge-forgotten"]
        monkeypatch.setitem(
            operations.OPERATIONS, "purge-forgotten", Operation(original.check, fine)
        )
        for name, op, when in (("a-hangs", "warm-index", PAST), ("b-fine", "purge-forgotten", NOW)):
            await execute_query(
                """INSERT INTO schedules (name, operation, arguments, cron_expression, next_run_at)
                   VALUES (%s, %s, %s::jsonb, '* * * * *', %s)""",
                (name, op, '{"older_than_days": 30}' if op == "purge-forgotten" else "{}", when),
            )

        with caplog.at_level("INFO"):
            await loop.tick(NOW)

        hung = await fetch_one("SELECT * FROM schedules WHERE name = 'a-hangs'")
        assert hung["last_status"] == "failed"
        assert "statement timeout" in hung["last_error"]
        assert ran, "the next due schedule should still run in the same tick"
        assert (await fetch_one("SELECT last_status FROM schedules WHERE name = 'b-fine'"))[
            "last_status"
        ] == "ok"

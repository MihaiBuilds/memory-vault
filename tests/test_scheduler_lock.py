"""
One scheduler per database, and what happens when it loses its lock.

The lock is a Postgres session advisory lock held on a connection of the
scheduler's own, kept open for the life of the process. A pooled connection
would be handed back and the lock would go with whoever borrowed it next.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from memory_vault.models.db import execute_query, fetch_one
from memory_vault.scheduler import loop, operations
from memory_vault.scheduler.operations import Operation

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
async def _clean_schedules():
    await execute_query("DELETE FROM schedules")
    yield
    await execute_query("DELETE FROM schedules")


async def _lock_holder_pid() -> int | None:
    row = await fetch_one(
        """SELECT pid FROM pg_locks
           WHERE locktype = 'advisory' AND granted
             AND classid = %s AND objid = %s""",
        (loop.ADVISORY_LOCK_KEY >> 32, loop.ADVISORY_LOCK_KEY & 0xFFFFFFFF),
    )
    return row["pid"] if row else None


async def _wait_for(predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached in time")


class TestAdvisoryLock:
    async def test_a_second_scheduler_cannot_take_the_lock(self):
        first = await loop.acquire_lock()
        assert first is not None
        try:
            assert await loop.acquire_lock() is None
        finally:
            await first.close()

    async def test_the_lock_is_free_again_once_the_holder_closes(self):
        first = await loop.acquire_lock()
        await first.close()

        second = await loop.acquire_lock()

        assert second is not None
        await second.close()

    async def test_run_scheduler_exits_nonzero_with_a_message_when_the_lock_is_held(self, capsys):
        holder = await loop.acquire_lock()
        try:
            code = await loop.run_scheduler(install_signal_handlers=False)
        finally:
            await holder.close()

        assert code != 0
        assert "already running" in capsys.readouterr().err

    async def test_lock_is_held_reports_a_live_lock_and_a_dead_connection(self):
        conn = await loop.acquire_lock()
        assert await loop.lock_is_held(conn) is True

        await conn.close()

        assert await loop.lock_is_held(conn) is False


class TestRunScheduler:
    async def test_it_fires_due_schedules_then_stops_cleanly(self, monkeypatch):
        fired = asyncio.Event()

        async def _run(arguments):
            fired.set()
            return {"success": True}

        monkeypatch.setitem(
            operations.OPERATIONS,
            "warm-index",
            Operation(check=operations.OPERATIONS["warm-index"].check, run=_run),
        )
        await execute_query(
            """INSERT INTO schedules (name, operation, cron_expression, next_run_at)
               VALUES ('s', 'warm-index', '* * * * *', %s)""",
            (datetime.now(UTC) - timedelta(minutes=1),),
        )
        stop = asyncio.Event()
        task = asyncio.create_task(
            loop.run_scheduler(poll_interval=0.05, stop=stop, install_signal_handlers=False)
        )

        await asyncio.wait_for(fired.wait(), timeout=5)
        stop.set()
        code = await asyncio.wait_for(task, timeout=5)

        assert code == 0
        assert await _lock_holder_pid() is None, "the lock is released on a clean stop"

    async def test_it_exits_nonzero_when_the_lock_connection_is_lost(self):
        """
        A database restart drops the session, and the lock with it. Carrying on
        would let a second scheduler take the lock while this one still ticks.
        """
        stop = asyncio.Event()
        task = asyncio.create_task(
            loop.run_scheduler(poll_interval=0.05, stop=stop, install_signal_handlers=False)
        )
        await _wait_for(lambda: _has_holder())
        pid = await _lock_holder_pid()

        await execute_query("SELECT pg_terminate_backend(%s)", (pid,), commit=False)

        code = await asyncio.wait_for(task, timeout=5)
        assert code != 0


async def _has_holder() -> bool:
    return await _lock_holder_pid() is not None


class TestOffByDefault:
    def test_start_sh_starts_no_scheduler(self):
        script = (REPO / "scripts" / "start.sh").read_text()

        assert not re.search(r"memory-vault\s+scheduler", script)

    def test_the_api_and_mcp_processes_never_import_the_scheduler(self):
        for path in (REPO / "src" / "memory_vault").rglob("*.py"):
            if "scheduler" in path.parts or path.name == "cli.py":
                continue
            assert "memory_vault.scheduler" not in path.read_text(), (
                f"{path} must not start or import the scheduler"
            )

    def test_the_cli_only_imports_the_loop_when_the_command_runs(self):
        text = (REPO / "src" / "memory_vault" / "cli.py").read_text()
        top_level = [ln for ln in text.splitlines() if ln.startswith(("import ", "from "))]

        assert not [ln for ln in top_level if "scheduler" in ln]

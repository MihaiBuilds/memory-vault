"""
The shared purge and warm-up functions.

The CLI and the scheduler call the purge, and the MCP tool calls the count
that goes with it, so the scheduler never imports `memory_vault.mcp.server` and
the warm-up the scheduler runs is the same one `tests/test_warm_index.py`
EXPLAINs.
"""

from __future__ import annotations

import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from memory_vault.models.db import fetch_one
from memory_vault.services import maintenance


async def _insert_forgotten(days_ago: int) -> str:
    row = await fetch_one(
        """INSERT INTO chunks (space_id, content, embedding, metadata)
           VALUES ((SELECT id FROM memory_spaces ORDER BY name LIMIT 1), 'x',
                   %s::vector,
                   jsonb_build_object('forgotten', true,
                       'forgotten_at', (now() - make_interval(days => %s))::text))
           RETURNING id""",
        ("[" + ",".join(["0"] * 384) + "]", days_ago),
    )
    return str(row["id"])


async def _exists(chunk_id: str) -> bool:
    return await fetch_one("SELECT 1 AS x FROM chunks WHERE id = %s", (chunk_id,)) is not None


class TestPurge:
    async def test_deletes_old_forgotten_and_reports_counts(self):
        old = await _insert_forgotten(60)
        recent = await _insert_forgotten(1)

        result = await maintenance.purge_forgotten_memories(30)

        assert result == {"purged": 1, "remaining": 1}
        assert not await _exists(old)
        assert await _exists(recent)

    async def test_zero_days_still_works_for_manual_purges(self):
        recent = await _insert_forgotten(0)

        result = await maintenance.purge_forgotten_memories(0)

        assert result["purged"] == 1
        assert not await _exists(recent)

    async def test_default_age_constant_is_thirty(self):
        assert maintenance.DEFAULT_PURGE_AGE_DAYS == 30

    async def test_mcp_tool_goes_through_the_count(self, monkeypatch):
        from memory_vault.mcp import server

        calls = []

        async def _fake(days):
            calls.append(days)
            return 7

        monkeypatch.setattr(server, "count_matching_forgotten", _fake)

        result = json.loads(await server.purge_forgotten(older_than_days=12))

        assert calls == [12]
        assert result["success"] is True
        assert result["matching"] == 7
        assert result["deleted"] == 0
        assert result["command"] == "memory-vault purge-forgotten --older-than 12"

    async def test_mcp_tool_still_refuses_negative_ages(self):
        from memory_vault.mcp import server

        with pytest.raises(ToolError, match="older_than_days"):
            await server.purge_forgotten(older_than_days=-1)


class TestWarmIndex:
    async def test_cli_uses_the_services_query_object(self):
        """Same object, not a copy: tests/test_warm_index.py EXPLAINs the cli name."""
        from memory_vault import cli

        assert cli.WARM_INDEX_SQL is maintenance.WARM_INDEX_SQL

    async def test_raises_when_the_query_fails(self, monkeypatch):
        from memory_vault.models import db as db_mod

        async def _explode(*args, **kwargs):
            raise RuntimeError("index is gone")

        monkeypatch.setattr(db_mod, "fetch_all", _explode)

        with pytest.raises(RuntimeError, match="index is gone"):
            await maintenance.warm_index()

    async def test_does_not_close_the_pool(self, monkeypatch):
        from memory_vault.models import db as db_mod

        closed = []

        async def _record():
            closed.append(1)

        monkeypatch.setattr(db_mod, "close_pool", _record)

        await maintenance.warm_index()

        assert closed == []

    async def test_returns_elapsed_milliseconds(self):
        assert isinstance(await maintenance.warm_index(), int)


class TestCliPurge:
    async def test_cli_purge_calls_the_service(self, monkeypatch, capsys):
        from memory_vault import cli
        from memory_vault.models import db as db_mod

        calls = []

        async def _fake(days):
            calls.append(days)
            return {"purged": 2, "remaining": 5}

        async def _keep_pool_open():
            return None

        monkeypatch.setattr(maintenance, "purge_forgotten_memories", _fake)
        monkeypatch.setattr(db_mod, "close_pool", _keep_pool_open)

        await cli._cmd_purge_forgotten(14)

        out = capsys.readouterr().out
        assert calls == [14]
        assert "Purged 2 memory(ies) forgotten more than 14 day(s) ago. 5" in out

    async def test_cli_purge_reports_a_failure_and_exits_nonzero(self, monkeypatch, capsys):
        from memory_vault import cli
        from memory_vault.models import db as db_mod

        async def _explode(days):
            raise RuntimeError("db down")

        async def _keep_pool_open():
            return None

        monkeypatch.setattr(maintenance, "purge_forgotten_memories", _explode)
        monkeypatch.setattr(db_mod, "close_pool", _keep_pool_open)

        with pytest.raises(SystemExit) as exit_info:
            await cli._cmd_purge_forgotten(14)

        assert exit_info.value.code == 1
        assert "Purge failed: db down" in capsys.readouterr().out

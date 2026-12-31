"""
The MCP tool `purge_forgotten` deletes nothing.

An agent that reads a recalled memory can be steered by text inside it, so no
MCP tool may delete a memory for good. The tool counts the forgotten memories
that match and returns the command a person can run. The CLI and scheduled
purges are the places that delete, and their tests are elsewhere.
"""

from __future__ import annotations

import json
import shlex
import sys

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from memory_vault import cli
from memory_vault.api import app as app_module
from memory_vault.mcp import http_transport
from memory_vault.mcp import server as mcp
from memory_vault.models.db import execute_query, fetch_one
from memory_vault.services import maintenance

# The Streamable HTTP helpers the transport tests already use.
from tests.test_mcp_http_mount import (
    _INITIALIZE,
    _LOCAL,
    _STREAMABLE_HEADERS,
    STREAMABLE_URL,
    _client,
    _sse_json,
)

pytestmark = pytest.mark.asyncio

OLD_TEXT = "Alice and Bob discussed Postgres in Boston, a memory forgotten long ago."


async def _remember(text: str) -> str:
    return json.loads(await mcp.remember(text=text))["chunk_id"]


async def _backdate_forget(chunk_id: str, days: int) -> None:
    await execute_query(
        """UPDATE chunks
           SET metadata = jsonb_set(
               metadata, '{forgotten_at}',
               to_jsonb((now() - make_interval(days => %s))::text))
           WHERE id = %s""",
        (days, chunk_id),
    )


async def _backdate_forget_by_a_minute(chunk_id: str) -> None:
    """Put `forgotten_at` a minute in the past.

    `forget` stamps `forgotten_at` from this process's clock, while the count and
    the purge compare it with Postgres's `now()`. If the two clocks differ by a
    few milliseconds, a memory forgotten "just now" can sit a hair in the future
    and miss a 0-day count. These tests are about what the count matches, not
    about how well two clocks agree, so the recent memory starts a minute back.
    A minute is still far younger than any of the 1, 7 and 30 day limits.
    """
    await execute_query(
        """UPDATE chunks
           SET metadata = jsonb_set(
               metadata, '{forgotten_at}',
               to_jsonb((now() - interval '1 minute')::text))
           WHERE id = %s""",
        (chunk_id,),
    )


async def _seed() -> dict[str, str]:
    """One memory forgotten 60 days ago, one forgotten a minute ago, one active."""
    old = await _remember(OLD_TEXT)
    recent = await _remember("Carol met Dan in Paris, a memory forgotten just now.")
    active = await _remember("Erin works with Postgres in Berlin, a memory that stays.")
    await mcp.forget(chunk_id=old)
    await _backdate_forget(old, 60)
    await mcp.forget(chunk_id=recent)
    await _backdate_forget_by_a_minute(recent)
    return {"old": old, "recent": recent, "active": active}


async def _state() -> tuple[int, int, int]:
    """Row counts that a deletion would change: chunks, entity mentions, relationships."""
    chunks = await fetch_one("SELECT count(*) AS n FROM chunks")
    mentions = await fetch_one("SELECT count(*) AS n FROM entity_mentions")
    relations = await fetch_one("SELECT count(*) AS n FROM relationships")
    return chunks["n"], mentions["n"], relations["n"]


async def _exists(chunk_id: str) -> bool:
    return (await fetch_one("SELECT 1 AS x FROM chunks WHERE id = %s", (chunk_id,))) is not None


class TestNothingIsDeleted:
    @pytest.mark.parametrize("days", [None, 0, 30, 1, 3650], ids=["default", "0", "30", "1", "max"])
    async def test_no_row_and_no_graph_row_goes(self, days):
        ids = await _seed()
        before = await _state()
        assert before[0] == 3

        raw = await (mcp.purge_forgotten() if days is None else mcp.purge_forgotten(days))
        result = json.loads(raw)

        assert result["success"] is True
        assert result["deleted"] == 0
        assert await _state() == before
        for chunk_id in ids.values():
            assert await _exists(chunk_id)

    async def test_a_negative_age_still_gets_the_error_and_deletes_nothing(self):
        await _seed()
        before = await _state()

        with pytest.raises(ToolError, match="older_than_days must be between 0 and 3650"):
            await mcp.purge_forgotten(older_than_days=-1)

        assert await _state() == before

    async def test_the_shared_purge_function_is_never_called(self, monkeypatch):
        await _seed()

        async def _explode(days):
            raise AssertionError("the MCP tool must not purge")

        monkeypatch.setattr(maintenance, "purge_forgotten_memories", _explode)

        result = json.loads(await mcp.purge_forgotten(older_than_days=0))

        assert result["success"] is True

    async def test_the_server_module_no_longer_imports_the_purge_function(self):
        assert not hasattr(mcp, "purge_forgotten_memories")

    async def test_a_call_through_the_stdio_server_leaves_every_row(self):
        await _seed()
        before = await _state()

        await mcp.mcp.call_tool("purge_forgotten", {"older_than_days": 0})

        assert await _state() == before

    async def test_a_call_through_the_http_server_leaves_every_row(self, monkeypatch, auth_headers):
        await _seed()
        before = await _state()
        monkeypatch.setenv("MCP_HTTP_ENABLED", "true")
        app = app_module.create_app()

        async with http_transport.mcp_http_lifespan(app), await _client(app, _LOCAL) as client:
            session = await _http_session(client, auth_headers)
            reply = await client.post(
                STREAMABLE_URL,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "purge_forgotten", "arguments": {"older_than_days": 0}},
                },
                headers=session,
            )

        assert reply.status_code == 200
        payload = json.loads(_sse_json(reply)["result"]["content"][0]["text"])
        assert payload["deleted"] == 0
        assert await _state() == before


async def _http_session(client, auth_headers) -> dict[str, str]:
    headers = {**_STREAMABLE_HEADERS, **auth_headers}
    init = await client.post(STREAMABLE_URL, json=_INITIALIZE, headers=headers)
    session = {
        **headers,
        "mcp-session-id": init.headers["mcp-session-id"],
        "mcp-protocol-version": "2025-03-26",
    }
    await client.post(
        STREAMABLE_URL,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=session,
    )
    return session


class TestWhatItReturns:
    async def test_the_count_the_command_and_the_message(self):
        await _seed()

        result = json.loads(await mcp.purge_forgotten(older_than_days=30))

        assert set(result) == {
            "success",
            "deleted",
            "matching",
            "older_than_days",
            "command",
            "message",
        }
        assert result["deleted"] == 0
        assert result["matching"] == 1, "only the memory forgotten 60 days ago is 30 days old"
        assert result["older_than_days"] == 30
        assert result["command"] == "memory-vault purge-forgotten --older-than 30"

    async def test_the_old_keys_are_gone(self):
        result = json.loads(await mcp.purge_forgotten())

        assert "purged" not in result
        assert "remaining" not in result

    @pytest.mark.parametrize(("days", "expected"), [(0, 2), (30, 1), (60, 1), (61, 0)])
    async def test_matching_counts_forgotten_memories_at_least_that_old(self, days, expected):
        await _seed()

        result = json.loads(await mcp.purge_forgotten(older_than_days=days))

        assert result["matching"] == expected

    async def test_nothing_forgotten_means_zero_matching(self):
        await _remember("Only an active memory here.")

        result = json.loads(await mcp.purge_forgotten(older_than_days=0))

        assert result["success"] is True
        assert result["matching"] == 0

    async def test_the_message_says_what_a_person_needs_to_decide(self):
        message = json.loads(await mcp.purge_forgotten(older_than_days=0))["message"]
        lowered = message.lower()

        assert "nothing was deleted" in lowered
        assert "for good" in lowered
        assert "do not run this command yourself" in lowered
        assert "show it to the user" in lowered
        assert "does not show which" in lowered
        assert "below 7" in lowered
        assert "last week" in lowered

    @pytest.mark.parametrize("days", [0, 6, 7, 30, 365])
    async def test_the_command_parses_with_the_real_cli_parser(self, days, monkeypatch):
        command = json.loads(await mcp.purge_forgotten(older_than_days=days))["command"]
        words = shlex.split(command)
        seen: list[int] = []

        def _record(older_than_days):
            seen.append(older_than_days)

        monkeypatch.setattr(cli, "_cmd_purge_forgotten", _record)
        monkeypatch.setattr(cli.asyncio, "run", lambda _result: None)
        monkeypatch.setattr(sys, "argv", words)

        cli.main()

        assert seen == [days]


class TestSameAgeRuleAsThePurge:
    @pytest.mark.parametrize("days", [0, 30, 60])
    async def test_matching_equals_what_the_purge_then_deletes(self, days):
        await _seed()

        matching = json.loads(await mcp.purge_forgotten(older_than_days=days))["matching"]
        purged = (await maintenance.purge_forgotten_memories(days))["purged"]

        assert matching == purged

    async def test_both_use_one_shared_condition(self):
        # One condition, so the count cannot drift from what a purge deletes.
        assert maintenance.FORGOTTEN_AT_LEAST_DAYS_OLD in maintenance._LOCK_PURGEABLE_SQL
        assert maintenance.FORGOTTEN_AT_LEAST_DAYS_OLD in maintenance._SPACES_WITH_PURGEABLE_SQL
        assert maintenance.FORGOTTEN_AT_LEAST_DAYS_OLD in maintenance.COUNT_MATCHING_SQL


class TestDescriptionAndAnnotations:
    def _check(self, tool) -> None:
        description = (tool.description or "").lower()
        assert "deletes nothing" in description
        assert "do not run" in description
        annotations = tool.annotations
        assert annotations is not None
        assert annotations.read_only_hint is True
        assert annotations.destructive_hint is False

    async def test_the_stdio_server_lists_it_as_read_only(self):
        tools = {t.name: t for t in await mcp.mcp.list_tools()}

        self._check(tools["purge_forgotten"])

    async def test_the_http_server_lists_it_the_same_way(self, monkeypatch, auth_headers):
        monkeypatch.setenv("MCP_HTTP_ENABLED", "true")
        app = app_module.create_app()

        async with http_transport.mcp_http_lifespan(app), await _client(app, _LOCAL) as client:
            session = await _http_session(client, auth_headers)
            listed = await client.post(
                STREAMABLE_URL,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                headers=session,
            )

        tools = {t["name"]: t for t in _sse_json(listed)["result"]["tools"]}
        tool = tools["purge_forgotten"]
        assert "deletes nothing" in tool["description"].lower()
        assert "do not run" in tool["description"].lower()
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False

    async def test_the_tool_keeps_its_name_and_its_default_age(self):
        tools = {t.name: t for t in await mcp.mcp.list_tools()}

        assert "purge_forgotten" in tools
        schema = tools["purge_forgotten"].input_schema
        assert schema["properties"]["older_than_days"]["default"] == 30

    async def test_forget_no_longer_promises_recovery(self):
        tools = {t.name: t for t in await mcp.mcp.list_tools()}
        text = (tools["forget"].description or "").lower()

        assert "potential recovery" not in text
        assert "no command to restore" in text or "no restore" in text

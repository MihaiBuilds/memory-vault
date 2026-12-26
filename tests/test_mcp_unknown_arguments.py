"""
Every MCP tool refuses an argument it does not declare.

The one exception is `memory_status`, which only reads and has no arguments.
"""

from __future__ import annotations

import json

import pytest

from memory_vault.mcp import server as mcp_server
from memory_vault.models.db import fetch_all
from tests.test_mcp_recall_arguments import _call, _call_over_http, _text

SECRET = "SECRET-VALUE-123"

# tool, arguments with one wrong name, that name, the accepted names
CASES = [
    ("remember", {"text": "Ada", "spaces": SECRET}, "spaces", "source, space, speaker, text"),
    ("forget", {"chunk_id": "x", "id": SECRET}, "id", "chunk_id"),
    ("move_memory", {"chunk_id": "x", "space": SECRET}, "space", "chunk_id, target_space"),
    ("purge_forgotten", {"days": SECRET}, "days", "older_than_days"),
]


async def _rows():
    return await fetch_all("SELECT id, space_id, importance, metadata FROM chunks ORDER BY id")


def _check(text: str, wrong: str, accepted: str) -> None:
    assert f"unknown argument(s): '{wrong}'" in text
    assert f"Accepted arguments: {accepted}." in text
    assert SECRET not in text
    assert "purge-forgotten" not in text


class TestEveryTool:
    @pytest.mark.parametrize(("tool", "arguments", "wrong", "accepted"), CASES)
    async def test_over_stdio(self, tool, arguments, wrong, accepted):
        await mcp_server.remember("a memory that must stay as it is")
        chunk = str((await _rows())[0]["id"])
        arguments = {k: (chunk if v == "x" else v) for k, v in arguments.items()}
        before = await _rows()

        result = await _call(tool, arguments)

        assert result.is_error is True
        _check(_text(result), wrong, accepted)
        assert await _rows() == before

    @pytest.mark.parametrize(("tool", "arguments", "wrong", "accepted"), CASES)
    async def test_over_http(self, monkeypatch, auth_headers, tool, arguments, wrong, accepted):
        result = await _call_over_http(monkeypatch, auth_headers, tool, arguments)

        assert result["isError"] is True
        _check(result["content"][0]["text"], wrong, accepted)
        assert await _rows() == []

    async def test_purge_forgotten_with_the_right_name(self):
        result = await _call("purge_forgotten", {"older_than_days": 7})

        assert json.loads(_text(result))["command"].endswith("--older-than 7")

    async def test_memory_status_still_ignores_an_extra_argument(self, monkeypatch, auth_headers):
        stdio = await _call("memory_status", {"random_string": "x"})
        http = await _call_over_http(
            monkeypatch, auth_headers, "memory_status", {"random_string": "x"}
        )

        assert stdio.is_error is False
        assert json.loads(_text(stdio))["status"] == "online"
        assert not http.get("isError")


class TestToolsAddedLater:
    async def test_with_and_without_arguments(self):
        from mcp.client import Client

        server = mcp_server._MemoryVaultServer("made-up")
        ran = []

        async def with_one(word: str = "") -> str:
            ran.append(word)
            return "done"

        async def with_none() -> str:
            ran.append("")
            return "done"

        server.add_tool(with_one)
        server.add_tool(with_none)

        async with Client(server) as client:
            one = await client.call_tool("with_one", {"wrod": SECRET})
            none = await client.call_tool("with_none", {"dry_run": True})

        assert one.is_error is True
        _check(_text(one), "wrod", "word")
        assert none.is_error is True
        assert "unknown argument(s): 'dry_run'" in _text(none)
        assert "Accepted arguments: none." in _text(none)
        assert ran == []

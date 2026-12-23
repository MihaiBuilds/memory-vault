"""
MCP `recall` refuses arguments it does not know, and a query that is too long.

`recall(space=...)` instead of `spaces` used to search every space and say
nothing. The query is capped at the same length as the REST search.
"""

from __future__ import annotations

import json

import pytest
from mcp.client import Client

from memory_vault import config
from memory_vault.api import schemas
from memory_vault.api.routers import search as search_router
from memory_vault.mcp import server as mcp_server


async def _call(tool: str, arguments: dict):
    async with Client(mcp_server.mcp) as client:
        return await client.call_tool(tool, arguments)


def _text(result) -> str:
    return "".join(c.text for c in result.content if getattr(c, "type", "") == "text")


class TestUnknownArguments:
    async def test_space_instead_of_spaces_is_an_error_that_names_spaces(self):
        await mcp_server.remember(text="a note about Ada Lovelace", space="default")

        result = await _call("recall", {"query": "Ada", "space": "nope"})

        assert result.is_error is True
        text = _text(result)
        assert "spaces" in text
        assert "Ada Lovelace" not in text, "no results may come back"

    async def test_the_error_does_not_echo_the_value_sent(self):
        result = await _call("recall", {"query": "Ada", "space": "SECRET-VALUE-123"})

        assert result.is_error is True
        assert "SECRET-VALUE-123" not in _text(result)

    async def test_spaces_still_works(self):
        await mcp_server.remember(text="a note about Ada Lovelace", space="default")

        result = await _call("recall", {"query": "Ada", "spaces": ["default"]})

        assert result.is_error is False
        assert "Ada Lovelace" in _text(result)

    async def test_every_documented_argument_is_still_accepted(self):
        result = await _call(
            "recall",
            {
                "query": "Ada",
                "spaces": ["default"],
                "since": "2020-01-01",
                "limit": 5,
                "max_tokens": 500,
                "ef_search": 100,
            },
        )

        assert result.is_error is False

    async def test_other_tools_keep_their_behaviour(self):
        result = await _call("memory_status", {})

        assert result.is_error is False


class TestQueryLength:
    def test_rest_and_mcp_share_one_limit(self):
        assert config.QUERY_MAX_LENGTH == 8_000
        assert mcp_server.QUERY_MAX_LENGTH is config.QUERY_MAX_LENGTH
        assert schemas.QUERY_MAX_LENGTH is config.QUERY_MAX_LENGTH
        assert search_router.QUERY_MAX_LENGTH is config.QUERY_MAX_LENGTH

    async def test_8001_characters_are_refused_with_a_clear_message(self, monkeypatch):
        async def _must_not_search(*a, **kw):
            raise AssertionError("a query that is too long must not be searched")

        monkeypatch.setattr(mcp_server, "hybrid_search", _must_not_search)

        result = json.loads(await mcp_server.recall("a" * 8_001))

        assert result.get("status") == "error"
        assert result["results"] == []
        assert "8,000" in result["message"]

    async def test_8001_characters_are_refused_over_the_protocol_too(self):
        result = await _call("recall", {"query": "a" * 8_001})

        answer = json.loads(_text(result))
        assert "8,000" in answer["message"]
        assert answer["results"] == []

    async def test_8000_characters_are_searched(self, monkeypatch):
        seen = []
        real = mcp_server.hybrid_search

        async def _spy(*a, **kw):
            seen.append(len(kw["query_text"]))
            return await real(*a, **kw)

        monkeypatch.setattr(mcp_server, "hybrid_search", _spy)

        result = json.loads(await mcp_server.recall("a" * 8_000))

        assert result["status"] == "ok"
        assert seen == [8_000]

    @pytest.mark.parametrize("n", [8_000, 8_001])
    async def test_rest_agrees_at_the_same_boundary(self, client, auth_headers, n):
        r = await client.post("/api/search", json={"query": "a" * n}, headers=auth_headers)

        assert r.status_code == (200 if n == 8_000 else 422)

"""
The text "null" is not a way to read every space.

The SDK reads a string as JSON for some arguments before our code runs, so
`"null"` could arrive as no value at all, which means every space. Which
arguments it reads that way differs between the SDK versions we allow.
"""

from __future__ import annotations

import json

import pytest

from memory_vault.mcp import server as mcp_server
from memory_vault.models.db import execute_query
from tests.test_mcp_recall_arguments import _call, _call_over_http, _text

TEXTS = ["null", " null ", "\tnull\n"]
WORK = "Ada Lovelace wrote the notes. WORKMARK"
HOME = "Ada Lovelace kept a garden. HOMEMARK"
NAMED = "Ada Lovelace drew a map. NULLMARK"


@pytest.fixture(autouse=True)
async def _spaces():
    async def remove() -> None:
        await execute_query(
            "DELETE FROM memory_spaces WHERE name IN ('work', 'home', 'null')", commit=True
        )

    await remove()
    await execute_query("INSERT INTO memory_spaces (name) VALUES ('work'), ('home')", commit=True)
    await mcp_server.remember(WORK, space="work")
    await mcp_server.remember(HOME, space="home")
    yield
    await execute_query("DELETE FROM chunks", commit=True)
    await remove()


async def _space_called_null() -> None:
    await execute_query("INSERT INTO memory_spaces (name) VALUES ('null')", commit=True)
    await mcp_server.remember(NAMED, space="null")


async def _answer(transport, monkeypatch, auth_headers, tool, arguments) -> tuple[bool, str]:
    if transport == "stdio":
        result = await _call(tool, arguments)
        return bool(result.is_error), _text(result)
    result = await _call_over_http(monkeypatch, auth_headers, tool, arguments)
    return bool(result.get("isError")), "".join(c.get("text", "") for c in result["content"])


def _marks(text: str) -> set[str]:
    return {m for m in ("WORKMARK", "HOMEMARK", "NULLMARK") if m in text}


@pytest.mark.parametrize("transport", ["stdio", "http"])
class TestTheTextNull:
    @pytest.mark.parametrize("value", TEXTS)
    async def test_recall_refuses_it(self, monkeypatch, auth_headers, transport, value):
        is_error, text = await _answer(
            transport, monkeypatch, auth_headers, "recall", {"query": "Ada", "spaces": value}
        )

        assert _marks(text) == set(), text
        assert is_error is True
        assert "Leave it out to use every space." in text

    @pytest.mark.parametrize("value", TEXTS)
    async def test_list_memories_takes_it_as_a_name(
        self, monkeypatch, auth_headers, transport, value
    ):
        _is_error, text = await _answer(
            transport, monkeypatch, auth_headers, "list_memories", {"space": value}
        )

        assert _marks(text) == set(), text
        assert json.loads(text)["unknown_spaces"] == [value]

    async def test_a_space_really_called_null_is_read(self, monkeypatch, auth_headers, transport):
        await _space_called_null()

        for tool, arguments in (
            ("recall", {"query": "Ada", "spaces": ["null"]}),
            ("list_memories", {"space": "null"}),
        ):
            is_error, text = await _answer(transport, monkeypatch, auth_headers, tool, arguments)

            assert is_error is False, text
            assert _marks(text) == {"NULLMARK"}, text

    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("recall", {"query": "Ada"}),
            ("recall", {"query": "Ada", "spaces": None}),
            ("list_memories", {}),
            ("list_memories", {"space": None}),
        ],
    )
    async def test_no_value_still_means_every_space(
        self, monkeypatch, auth_headers, transport, tool, arguments
    ):
        is_error, text = await _answer(transport, monkeypatch, auth_headers, tool, arguments)

        assert is_error is False, text
        assert _marks(text) == {"WORKMARK", "HOMEMARK"}, text


async def test_the_name_does_not_stay_for_the_next_call():
    await _call("list_memories", {"space": "null"})

    result = await _call("list_memories", {})

    assert _marks(_text(result)) == {"WORKMARK", "HOMEMARK"}

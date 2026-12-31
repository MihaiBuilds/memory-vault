"""The MCP `list_memories` tool: a read-only, paginated listing of a space."""

import json
import logging

import pytest
import pytest_asyncio
from mcp.server.mcpserver.exceptions import ToolError
from psycopg_pool import PoolTimeout

from memory_vault.api import app as app_module
from memory_vault.mcp import http_transport
from memory_vault.mcp import server as mcp_server
from memory_vault.models.db import execute_query, fetch_all, fetch_one
from memory_vault.services import spaces
from memory_vault.services.ingestion import ingest_text
from tests.test_mcp_http_mount import _LOCAL, STREAMABLE_URL, _client, _sse_json
from tests.test_mcp_purge_forgotten import _http_session
from tests.test_mcp_recall_arguments import _call as _call_tool
from tests.test_mcp_recall_arguments import _call_over_http, _text

_SPACE_NAMES = ("list-a", "list-b")


@pytest_asyncio.fixture(autouse=True)
async def _spaces():
    async def remove() -> None:
        for table in ("chunks", "entities"):
            await execute_query(
                f"""DELETE FROM {table} WHERE space_id IN (
                       SELECT id FROM memory_spaces WHERE name = ANY(%s))""",
                (list(_SPACE_NAMES),),
                commit=True,
            )
        await execute_query(
            "DELETE FROM memory_spaces WHERE name = ANY(%s)",
            (list(_SPACE_NAMES),),
            commit=True,
        )

    await remove()
    for name in _SPACE_NAMES:
        await spaces.ensure_space(name)
    yield
    await remove()


async def _call(**kw):
    return json.loads(await mcp_server.list_memories(**kw))


async def _refused(**kw) -> str:
    with pytest.raises(ToolError) as caught:
        await mcp_server.list_memories(**kw)
    return str(caught.value)


async def _seed(*texts: str, space: str = "list-a") -> list[str]:
    return [await ingest_text(text, space=space) for text in texts]


def _ids(response) -> list[str]:
    return [m["chunk_id"] for m in response["memories"]]


async def test_row_and_envelope_shape():
    (chunk_id,) = await _seed("shape check")

    response = await _call(space="list-a")

    assert {k: v for k, v in response.items() if k != "memories"} == {
        "status": "ok",
        "space": "list-a",
        "total": 1,
        "limit": 50,
        "offset": 0,
        "returned": 1,
        "next_offset": None,
    }
    (row,) = response["memories"]
    assert set(row) == {
        "chunk_id",
        "space",
        "created_at",
        "importance",
        "source",
        "forgotten",
        "preview",
        "truncated",
    }
    assert row["chunk_id"] == chunk_id
    assert row["preview"] == "shape check"
    assert row["created_at"]


@pytest.mark.parametrize("limit", [0, 201])
async def test_limit_out_of_range_rejected(limit):
    assert await _refused(limit=limit) == "limit must be between 1 and 200."


@pytest.mark.parametrize("limit", [1, 200])
async def test_limit_bounds_accepted(limit):
    assert (await _call(limit=limit))["status"] == "ok"


async def test_negative_offset_rejected():
    assert await _refused(offset=-1) == "offset cannot be negative."


async def test_bad_sort_rejected():
    assert await _refused(sort="oldest") == "sort must be 'recent' or 'importance'."


@pytest.mark.parametrize("preview_chars", [0, 1001])
async def test_preview_chars_out_of_range_rejected(preview_chars):
    message = await _refused(preview_chars=preview_chars)

    assert message == "preview_chars must be between 1 and 1000."


async def test_unknown_space_returns_zero_rows():
    await _seed("one")

    response = await _call(space="no-such-space")

    assert response["status"] == "ok"
    assert response["total"] == 0
    assert response["memories"] == []


async def test_space_filter_isolates():
    await _seed("a one", "a two")
    await _seed("b one", space="list-b")

    response = await _call(space="list-a")

    assert response["total"] == 2
    assert {m["space"] for m in response["memories"]} == {"list-a"}


async def test_no_space_means_all_spaces():
    await _seed("a one")
    await _seed("b one", space="list-b")

    response = await _call(space=None)

    assert response["total"] == 2
    assert {m["space"] for m in response["memories"]} == {"list-a", "list-b"}


async def test_an_empty_space_is_refused():
    await _seed("a one")

    assert "space must not be empty" in await _refused(space="")


async def test_forgotten_hidden_by_default():
    gone, _kept = await _seed("gone", "kept")
    await mcp_server.forget(gone)

    response = await _call(space="list-a")

    assert response["total"] == 1
    assert gone not in _ids(response)


async def test_forgotten_shown_when_requested():
    gone, kept = await _seed("gone", "kept")
    await mcp_server.forget(gone)

    response = await _call(space="list-a", include_forgotten=True)

    assert response["total"] == 2
    assert {m["chunk_id"]: m["forgotten"] for m in response["memories"]} == {
        gone: True,
        kept: False,
    }


async def test_preview_truncated_at_preview_chars():
    await _seed("x" * 500)

    (row,) = (await _call(space="list-a", preview_chars=50))["memories"]

    assert row["preview"] == "x" * 50
    assert row["truncated"] is True


async def test_preview_boundary_exact_length():
    await _seed("y" * 50)

    (row,) = (await _call(space="list-a", preview_chars=50))["memories"]

    assert row["preview"] == "y" * 50
    assert row["truncated"] is False


async def test_preview_counts_characters():
    await _seed("🙂" * 10 + "z" * 10)

    (row,) = (await _call(space="list-a", preview_chars=10))["memories"]

    assert row["preview"] == "🙂" * 10
    assert row["truncated"] is True


async def test_pagination_disjoint_and_stable():
    seeded = await _seed("p1", "p2", "p3", "p4", "p5")

    pages = [await _call(space="list-a", limit=2, offset=o) for o in (0, 2, 4)]

    assert [p["total"] for p in pages] == [5, 5, 5]
    assert [p["returned"] for p in pages] == [2, 2, 1]
    assert [p["next_offset"] for p in pages] == [2, 4, None]
    ids = [chunk_id for p in pages for chunk_id in _ids(p)]
    assert len(ids) == len(set(ids)) == 5
    assert set(ids) == set(seeded)


async def test_offset_past_end():
    await _seed("one", "two")

    response = await _call(space="list-a", offset=10)

    assert response["status"] == "ok"
    assert response["total"] == 2
    assert response["memories"] == []
    assert response["next_offset"] is None


async def test_sort_importance():
    for chunk_id, importance in zip(await _seed("i1", "i2", "i3"), (0.2, 0.9, 0.5), strict=True):
        await execute_query(
            "UPDATE chunks SET importance = %s WHERE id = %s",
            (importance, chunk_id),
            commit=True,
        )

    response = await _call(space="list-a", sort="importance")

    assert [m["importance"] for m in response["memories"]] == pytest.approx([0.9, 0.5, 0.2])


@pytest.mark.parametrize("space", ["LIST-A", "list-a' OR '1'='1"])
async def test_space_name_is_exact_and_safe(space):
    await _seed("one")

    response = await _call(space=space)

    assert response["status"] == "ok"
    assert response["total"] == 0


async def test_matches_rest_endpoint(client, auth_headers):
    gone, _b, _c = await _seed("r1", "r2", "r3")
    await mcp_server.forget(gone)

    tool = await _call(space="list-a", limit=2, include_forgotten=True)
    rest = (
        await client.get(
            "/api/chunks",
            params={"space": "list-a", "limit": 2, "include_forgotten": "true"},
            headers=auth_headers,
        )
    ).json()

    assert tool["total"] == rest["total"] == 3
    assert _ids(tool) == [c["chunk_id"] for c in rest["chunks"]]


async def test_is_read_only():
    gone, _kept = await _seed("ro one", "ro two")
    await mcp_server.forget(gone)

    async def snapshot():
        chunks = await fetch_all(
            "SELECT id, importance, metadata, space_id, updated_at FROM chunks ORDER BY id"
        )
        queries = await fetch_one("SELECT COUNT(*) AS n FROM query_log")
        return chunks, queries["n"]

    before = await snapshot()
    await _call()
    await _call(space="list-a", sort="importance", include_forgotten=True)
    await _call(space="no-such-space")

    assert await snapshot() == before


async def test_no_memory_text_in_logs(caplog):
    await _seed("canary-text-7f3a")
    caplog.set_level(logging.DEBUG)
    caplog.clear()

    await _call(space="list-a")

    assert any("list_memories" in message for message in caplog.messages)
    for message in caplog.messages:
        assert "canary-text-7f3a" not in message
        assert "list-a" not in message


async def test_offline(monkeypatch):
    async def down() -> None:
        raise PoolTimeout("no connection")

    monkeypatch.setattr(mcp_server, "_ensure_db", down)

    result = await _call_tool("list_memories", {})

    assert result.is_error is True
    assert _text(result).endswith("The database is not available. Try again later.")
    # Arguments are checked before the database is touched.
    assert await _refused(limit=0) == "limit must be between 1 and 200."


async def test_query_failure_returns_error(monkeypatch):
    async def boom(**_kw):
        raise RuntimeError("query exploded")

    monkeypatch.setattr(mcp_server, "list_chunk_rows", boom)

    result = await _call_tool("list_memories", {})

    assert result.is_error is True
    assert _text(result).startswith(
        "Error executing tool list_memories: The server could not finish this call."
    )
    assert "query exploded" not in _text(result)


async def test_query_failure_does_not_log_the_error_text(monkeypatch, caplog):
    # A database error's text can echo parameter values, such as the space name.
    async def boom(**_kw):
        raise RuntimeError("bad value: list-a")

    monkeypatch.setattr(mcp_server, "list_chunk_rows", boom)
    # The default level: with DEBUG the log has the traceback, on purpose.
    caplog.set_level(logging.INFO)

    result = await _call_tool("list_memories", {"space": "list-a"})

    assert "bad value" not in _text(result)
    [line] = [m for m in caplog.messages if m.startswith("MCP call failed: tool list_memories")]
    assert ": RuntimeError at mcp/server.py:" in line
    assert "list-a" not in caplog.text


def _says_to_list_first(description: str) -> bool:
    text = " ".join(description.lower().split())
    return "skip or repeat" in text and "list everything first" in text


async def test_the_stdio_server_lists_it_as_read_only():
    tool = {t.name: t for t in await mcp_server.mcp.list_tools()}["list_memories"]

    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is True
    assert tool.annotations.destructive_hint is False
    assert _says_to_list_first(tool.description)


async def test_the_http_server_lists_it_as_read_only(monkeypatch, auth_headers):
    monkeypatch.setenv("MCP_HTTP_ENABLED", "true")
    app = app_module.create_app()

    async with http_transport.mcp_http_lifespan(app), await _client(app, _LOCAL) as client:
        session = await _http_session(client, auth_headers)
        listed = await client.post(
            STREAMABLE_URL,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers=session,
        )

    tool = {t["name"]: t for t in _sse_json(listed)["result"]["tools"]}["list_memories"]
    assert tool["annotations"]["readOnlyHint"] is True
    assert tool["annotations"]["destructiveHint"] is False
    assert _says_to_list_first(tool["description"])


_LIST_HINT = "To list one memory space use `space`, a single name."
_RECALL_HINT = "To filter by memory space use `spaces`, a list of names."


async def test_spaces_instead_of_space_is_refused():
    await _seed("canary-text-7f3a")

    result = await _call_tool("list_memories", {"spaces": ["nope"]})

    assert result.is_error is True
    text = _text(result)
    assert _LIST_HINT in text
    assert "canary-text-7f3a" not in text, "no rows may come back"
    assert "nope" not in text


async def test_spaces_instead_of_space_is_refused_over_http(monkeypatch, auth_headers):
    await _seed("canary-text-7f3a")

    result = await _call_over_http(monkeypatch, auth_headers, "list_memories", {"spaces": ["nope"]})

    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert _LIST_HINT in text
    assert "canary-text-7f3a" not in text, "no rows may come back"
    assert "nope" not in text


async def test_each_tool_gets_its_own_hint():
    result = await _call_tool("recall", {"query": "x", "space": "nope"})

    text = _text(result)
    assert text.endswith(_RECALL_HINT)
    assert "To list one memory space" not in text


async def test_every_documented_argument_is_accepted():
    await _seed("canary-text-7f3a")

    result = await _call_tool(
        "list_memories",
        {
            "space": "list-a",
            "limit": 5,
            "offset": 0,
            "sort": "recent",
            "include_forgotten": True,
            "preview_chars": 50,
        },
    )

    assert result.is_error is False

"""The chunk list query shared by the REST route and the MCP `list_memories` tool."""

import pytest_asyncio

from memory_vault.mcp import server as mcp_server
from memory_vault.models.db import execute_query
from memory_vault.services import spaces
from memory_vault.services.chunks import list_chunk_rows, parse_metadata
from memory_vault.services.ingestion import ingest_text

_SPACE_NAMES = ("svc-a", "svc-b")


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


async def test_space_filter_and_total():
    for text in ("a1", "a2"):
        await ingest_text(text, space="svc-a")
    await ingest_text("b1", space="svc-b")

    rows, total = await list_chunk_rows(space="svc-a")

    assert total == 2
    assert {r["space"] for r in rows} == {"svc-a"}
    assert set(rows[0]) >= {
        "id",
        "content",
        "source",
        "speaker",
        "importance",
        "created_at",
        "metadata",
        "space",
    }


async def test_unknown_space_is_empty():
    await ingest_text("a1", space="svc-a")

    assert await list_chunk_rows(space="no-such-space") == ([], 0)


async def test_forgotten_excluded_unless_asked():
    chunk_id = await ingest_text("gone", space="svc-a")
    await ingest_text("kept", space="svc-a")
    await mcp_server.forget(chunk_id)

    assert (await list_chunk_rows(space="svc-a"))[1] == 1
    assert (await list_chunk_rows(space="svc-a", include_forgotten=True))[1] == 2


def test_parse_metadata():
    assert parse_metadata(None) == {}
    assert parse_metadata('{"forgotten": true}') == {"forgotten": True}
    assert parse_metadata("not json") == {}
    assert parse_metadata({"a": 1}) == {"a": 1}

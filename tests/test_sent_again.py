"""
A memory without names is read for names again when it is sent again.
"""

from __future__ import annotations

import contextlib
import json

import numpy as np
import pytest

from memory_vault.adapters.base import RawChunk
from memory_vault.extraction import spacy_extractor
from memory_vault.models.db import execute_query, fetch_all, fetch_one, get_pool
from memory_vault.services import ingestion
from memory_vault.services.ingestion import IngestionPipeline

AGAIN = "Nothing new was stored. Names were looked for again."
TEXT = "Ada Lovelace met Charles Babbage in London."


@contextlib.contextmanager
def _without_names():
    """Store while no names can be found, as after a stop during reading."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(spacy_extractor, "_get_nlp", lambda: None)
        yield


async def _named(chunk_id) -> int:
    row = await fetch_one(
        "SELECT count(*) AS n FROM entity_mentions WHERE chunk_id = %s", (chunk_id,)
    )
    return row["n"]


async def _chunk_ids(source_file: str) -> list:
    rows = await fetch_all(
        "SELECT id FROM chunks WHERE metadata->>'source_file' = %s ORDER BY chunk_index",
        (source_file,),
    )
    return [r["id"] for r in rows]


async def _remember(text: str) -> dict:
    from memory_vault.mcp.server import remember

    return json.loads(await remember(text))


class TestOverMcp:
    async def test_the_names_are_there_afterwards(self):
        with _without_names():
            first = await _remember(TEXT)
        assert await _named(first["chunk_id"]) == 0

        again = await _remember(TEXT)

        assert (again["stored"], again["duplicate"]) == (False, True)
        assert again["existing_chunk_id"] == first["chunk_id"]
        assert again["message"] == f"This memory already exists (exact duplicate). {AGAIN}"
        assert await _named(first["chunk_id"]) > 0

    async def test_a_memory_with_names_is_not_read_again(self):
        first = await _remember(TEXT)
        before = await _named(first["chunk_id"])

        again = await _remember(TEXT)

        assert again["message"] == "This memory already exists (exact duplicate)."
        assert await _named(first["chunk_id"]) == before > 0

    async def test_a_memory_that_has_no_names_is_read_each_time(self):
        await _remember("nothing to find here")

        answers = [await _remember("nothing to find here") for _ in range(2)]

        assert all(a["message"].endswith(AGAIN) for a in answers)

    async def test_a_forgotten_memory_stays_as_it_is(self):
        from memory_vault.mcp.server import forget

        with _without_names():
            first = await _remember(TEXT)
        await forget(first["chunk_id"])

        again = await _remember(TEXT)

        assert again["message"] == "This memory already exists (exact duplicate)."
        assert await _named(first["chunk_id"]) == 0

    async def test_the_memory_that_caused_the_duplicate_is_the_one_read(self, client, auth_headers):
        with _without_names():
            await client.post(
                "/api/ingest/file", headers=auth_headers, files={"file": ("a.txt", TEXT)}
            )
            # A file chunk does not count as the same memory for MCP.
            (file_chunk,) = await _chunk_ids("a.txt")
            await execute_query(
                """UPDATE chunks SET metadata = metadata || jsonb_build_object('content_hash',
                   encode(sha256(convert_to(content, 'UTF8')), 'hex')) WHERE id = %s""",
                (file_chunk,),
            )
            first = await _remember(TEXT)

        again = await _remember(TEXT)

        assert again["existing_chunk_id"] == first["chunk_id"]
        assert await _named(first["chunk_id"]) > 0
        assert await _named(file_chunk) == 0


class TestAsAFile:
    async def test_single_upload(self, client, auth_headers):
        async def upload():
            r = await client.post(
                "/api/ingest/file", headers=auth_headers, files={"file": ("a.txt", TEXT)}
            )
            return r.json()

        with _without_names():
            await upload()
        (chunk,) = await _chunk_ids("a.txt")

        again = await upload()

        assert (again["stored"], again["chunks_created"]) == (False, 0)
        assert again["message"] == f"Ingested 0 chunks from a.txt. {AGAIN}"
        assert await _named(chunk) > 0

    async def test_a_batch(self, client, auth_headers):
        async def upload(*names):
            r = await client.post(
                "/api/ingest/files",
                headers=auth_headers,
                files=[("files", (name, TEXT)) for name in names],
            )
            return r.json()

        with _without_names():
            await upload("a.txt")
        (chunk,) = await _chunk_ids("a.txt")

        again = await upload("a.txt", "b.txt")

        assert [f["note"] for f in again["files"]] == [AGAIN, None]
        assert (again["files_unchanged"], again["files_succeeded"]) == (1, 1)
        assert await _named(chunk) > 0

    async def test_no_sentence_when_something_new_was_stored(self, client, auth_headers):
        async def upload(text):
            r = await client.post(
                "/api/ingest/file", headers=auth_headers, files={"file": ("a.txt", text)}
            )
            return r.json()

        with _without_names():
            await upload(TEXT)

        longer = await upload(TEXT + "\n\n---\n\nGrace Hopper wrote to Alan Turing.")

        assert longer["message"] == "Ingested 1 chunks from a.txt"
        assert all([await _named(c) for c in await _chunk_ids("a.txt")])

    async def test_the_command_line(self, tmp_path, capsys, monkeypatch):
        from memory_vault import cli
        from memory_vault.models import db

        async def keep_open():
            return None

        monkeypatch.setattr(db, "close_pool", keep_open)
        path = tmp_path / "a.txt"
        path.write_text(TEXT)
        with _without_names():
            await cli._cmd_ingest(str(path), "default")
        capsys.readouterr()

        await cli._cmd_ingest(str(path), "default")

        assert capsys.readouterr().out.splitlines() == [
            "Ingested: 0 chunks created, 0 failed",
            AGAIN,
        ]
        (chunk,) = await _chunk_ids(str(path.resolve()))
        assert await _named(chunk) > 0


def _part(index: int, source_file: str = "a.txt") -> RawChunk:
    return RawChunk(
        text=f"Ada Lovelace met Charles Babbage on day {index}.",
        speaker="human",
        timestamp=None,
        chunk_index=index,
        metadata={"source_file": source_file, "source": "plaintext"},
    )


async def _store_part(part: RawChunk, space_id: int) -> str:
    pool = await get_pool()
    async with pool.connection() as conn:
        return await IngestionPipeline()._insert_chunk(conn, part, np.zeros(384), space_id)


async def _space_id(name: str) -> int:
    await execute_query(
        "INSERT INTO memory_spaces (name) VALUES (%s) ON CONFLICT DO NOTHING", (name,)
    )
    row = await fetch_one("SELECT id FROM memory_spaces WHERE name = %s", (name,))
    return row["id"]


class TestTheLookupOfPartsStoredBefore:
    @pytest.mark.parametrize("parts", [1, 500])
    async def test_the_file_name_is_passed_once_whatever_the_number_of_parts(
        self, monkeypatch, parts
    ):
        passed = []

        async def record(_sql, params):
            passed.append(params)
            return []

        monkeypatch.setattr(ingestion, "fetch_all", record)

        await ingestion._without_names([_part(i) for i in range(parts)], 1)

        (params,) = passed
        values = [v for p in params for v in (p if isinstance(p, list) else [p])]
        assert values.count("a.txt") == 1

    async def test_it_gives_the_nameless_parts_of_this_file_and_space_in_their_order(self):
        here = await _space_id("default")
        elsewhere = await _space_id("lookup-elsewhere")
        parts = [_part(i) for i in range(6)]
        try:
            # Stored last part first, so that the order is not that of the rows.
            ids = {p.chunk_index: await _store_part(p, here) for p in reversed(parts)}
            await _store_part(parts[0], elsewhere)
            await _store_part(_part(0, "b.txt"), here)
            await execute_query(
                """UPDATE chunks SET metadata = metadata || '{"forgotten": true}'
                   WHERE id = %s""",
                (ids[1],),
            )
            await ingestion._run_extraction(ids[3], parts[3].text, here)
            never_stored = _part(6)

            found = await ingestion._without_names([*parts, never_stored], here)

            assert found == [(ids[i], parts[i].text) for i in (0, 2, 4, 5)]
        finally:
            await execute_query("DELETE FROM chunks WHERE space_id = %s", (elsewhere,))
            await execute_query("DELETE FROM memory_spaces WHERE id = %s", (elsewhere,))

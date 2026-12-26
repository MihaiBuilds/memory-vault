"""
The answer of a batch upload, file by file, and uploads while the database is away.

Every file of a batch is judged by itself, by its place in the upload, and the
list is in upload order. An upload that cannot reach the database says so with
the same text as every other request.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import psycopg
import pytest
import pytest_asyncio
from psycopg_pool import PoolTimeout

from memory_vault.models.db import close_pool, execute_query, fetch_all, fetch_one, init_pool
from memory_vault.services import ingestion

pytestmark = pytest.mark.asyncio

NUL_REASON = "PostgreSQL text fields cannot contain NUL (0x00) bytes"
UNAVAILABLE = "Database temporarily unavailable."
USUAL = "Database temporarily unavailable. Please retry shortly."


@pytest_asyncio.fixture
async def own_pool(monkeypatch):
    """A pool of this test's own loop, with room for uploads that really overlap.

    The session pool can only open further connections while its own loop runs.
    """
    monkeypatch.setattr("memory_vault.models.db._pool", None)
    await init_pool(min_size=4, max_size=8)
    yield
    await close_pool()


def _md(name: str, text: str) -> tuple:
    return ("files", (name, text.encode(), "text/markdown"))


async def _batch(client, headers, files: list, space: str):
    return await client.post(
        "/api/ingest/files", files=files, data={"space": space}, headers=headers
    )


async def _single(client, headers, name: str, text: str, space: str):
    return await client.post(
        "/api/ingest/file",
        files={"file": (name, text.encode(), "text/markdown")},
        data={"space": space},
        headers=headers,
    )


async def _rows(space: str) -> list[tuple[str, str]]:
    """(source file, content) of every memory in `space`."""
    rows = await fetch_all(
        """SELECT c.metadata->>'source_file' AS sf, c.content FROM chunks c
           JOIN memory_spaces ms ON ms.id = c.space_id
           WHERE ms.name = %s ORDER BY sf, c.content""",
        (space,),
    )
    return [(r["sf"], r["content"]) for r in rows]


def _outcome(entry: dict) -> tuple:
    return (entry["filename"], entry["stored"], entry["error"] is None, entry["chunks_created"])


def _counts(body: dict) -> tuple:
    return (body["files_succeeded"], body["files_unchanged"], body["files_failed"])


class TestEveryFileIsJudgedByItself:
    FILES = [
        _md("blank.md", "   "),
        _md("good.md", "# Good\n\nThe first note."),
        _md("empty.md", ""),
        _md("good.md", "# Good\n\nA note with a \x00 in it."),
        _md("../bad.md", "# Bad\n\nNot taken."),
        _md("other.md", "# Other\n\nThe second note."),
    ]

    async def test_the_list_is_in_upload_order_with_its_own_results(self, client, auth_headers):
        r = await _batch(client, auth_headers, self.FILES, "br-order")

        assert r.status_code == 200, r.text
        body = r.json()
        assert [_outcome(f) for f in body["files"]] == [
            ("blank.md", False, False, 0),
            ("good.md", True, True, 1),
            ("empty.md", False, False, 0),
            ("good.md", False, False, 0),
            ("../bad.md", False, False, 0),
            ("other.md", True, True, 1),
        ]
        assert _counts(body) == (2, 0, 4)
        assert body["chunks_created"] == 2
        assert await _rows("br-order") == [
            ("good.md", "The first note."),
            ("other.md", "The second note."),
        ]
        assert body["files"][3]["error"] == NUL_REASON

    async def test_the_same_batch_again_changes_nothing(self, client, auth_headers):
        await _batch(client, auth_headers, self.FILES, "br-again")
        before = await _rows("br-again")

        r = await _batch(client, auth_headers, self.FILES, "br-again")

        body = r.json()
        assert [_outcome(f) for f in body["files"]][1] == ("good.md", False, True, 0)
        assert [_outcome(f) for f in body["files"]][5] == ("other.md", False, True, 0)
        assert _counts(body) == (0, 2, 4)
        assert body["chunks_created"] == 0
        assert "unchanged: good.md, other.md" in body["message"]
        assert await _rows("br-again") == before

    async def test_a_file_twice_in_one_batch(self, client, auth_headers):
        twice = [_md("twice.md", "# Twice\n\nOnly once."), _md("twice.md", "# Twice\n\nOnly once.")]

        body = (await _batch(client, auth_headers, twice, "br-twice")).json()

        assert [(f["stored"], f["chunks_created"]) for f in body["files"]] == [
            (True, 1),
            (False, 0),
        ]
        assert _counts(body) == (1, 1, 0)

    async def test_only_the_new_parts_are_counted(self, client, auth_headers):
        first = "# One\n\nAlready here."
        await _batch(client, auth_headers, [_md("grow.md", first)], "br-grow")

        r = await _batch(
            client, auth_headers, [_md("grow.md", first + "\n\n# Two\n\nNew.")], "br-grow"
        )

        body = r.json()
        assert [_outcome(f) for f in body["files"]] == [("grow.md", True, True, 1)]
        assert body["chunks_created"] == 1

    async def test_a_forgotten_memory_stays_forgotten(self, client, auth_headers):
        files = [_md("gone.md", "# Gone\n\nForgotten later.")]
        await _batch(client, auth_headers, files, "br-forgotten")
        row = await fetch_one(
            """SELECT c.id FROM chunks c JOIN memory_spaces ms ON ms.id = c.space_id
               WHERE ms.name = 'br-forgotten'"""
        )
        await client.delete(f"/api/chunks/{row['id']}", headers=auth_headers)

        body = (await _batch(client, auth_headers, files, "br-forgotten")).json()

        assert [_outcome(f) for f in body["files"]] == [("gone.md", False, True, 0)]
        assert _counts(body) == (0, 1, 0)

    async def test_a_file_with_nothing_to_store_has_failed(self, client, auth_headers):
        body = (
            await _batch(client, auth_headers, [_md("title.md", "# Only a title")], "br-title")
        ).json()

        assert [_outcome(f) for f in body["files"]] == [("title.md", False, False, 0)]
        assert body["files"][0]["error"] == "File contains nothing to store."
        assert _counts(body) == (0, 0, 1)

    async def test_a_single_upload_with_nothing_to_store_answers_as_before(
        self, client, auth_headers
    ):
        r = await _single(client, auth_headers, "title.md", "# Only a title", "br-title-one")

        assert r.status_code == 200, r.text
        assert (r.json()["stored"], r.json()["chunks_created"]) == (False, 0)

    async def test_files_are_processed_in_upload_order(self, monkeypatch):
        seen: list[str] = []

        async def record(self, job):
            seen.append(job.file_path)

        monkeypatch.setattr(ingestion.IngestionPipeline, "_process_file", record)
        pipeline = ingestion.IngestionPipeline(max_workers=1)
        names = [f"file-{i}" for i in range(12)]
        for name in names:
            pipeline.enqueue(name, 1)
        await pipeline.run_all()

        assert seen == names

    async def test_file_names_in_other_scripts_are_named_as_sent(self, client, auth_headers):
        names = ["Überblick für März.md", "with space 🚀.md", "笔记.md", "numere-și-coduri.txt"]
        texts = [
            "# Überblick\n\nDie Änderung ist fertig.",
            "# Rocket\n\nLaunched.",
            "# 笔记\n\n今天完成了。",
            "0042 7781-AB 3.14159 ROL-889",
        ]

        r = await _batch(
            client, auth_headers, [_md(n, t) for n, t in zip(names, texts, strict=True)], "br-lang"
        )

        body = r.json()
        assert [f["filename"] for f in body["files"]] == names
        assert _counts(body) == (4, 0, 0)
        assert {sf for sf, _ in await _rows("br-lang")} == set(names)


class TestAFileThatCannotBeRead:
    NAME = "note.m\u200bd"

    @pytest.fixture
    def failing_read(self, monkeypatch):
        real = Path.read_text

        def read_text(self, *args, **kwargs):
            if self.suffix == Path(TestAFileThatCannotBeRead.NAME).suffix:
                raise OSError(5, "Input/output error", str(self))
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)

    async def test_a_batch_gives_the_fixed_reason(self, client, auth_headers, failing_read):
        r = await _batch(client, auth_headers, [_md(self.NAME, "some text")], "br-read")

        assert r.status_code == 200, r.text
        assert [(f["filename"], f["error"]) for f in r.json()["files"]] == [
            (self.NAME, "Could not be ingested.")
        ]

    async def test_a_single_upload_gives_the_fixed_reason(self, client, auth_headers, failing_read):
        r = await _single(client, auth_headers, self.NAME, "some text", "br-read-one")

        assert r.status_code == 400, r.text
        assert r.json() == {"detail": f"Could not ingest {self.NAME}: Could not be ingested."}


class TestSingleUploadOfARefusedFile:
    async def test_the_answer_names_the_file_as_sent(self, client, auth_headers):
        r = await _single(client, auth_headers, "nul.md", "# N\n\na \x00 here", "br-nul")

        assert r.status_code == 400, r.text
        assert r.json()["detail"] == f"Could not ingest nul.md: {NUL_REASON}"


def _break_insert(monkeypatch, error: Exception, only: str = "BREAK"):
    """Make the insert of a memory that holds `only` fail with `error`."""
    real = ingestion.IngestionPipeline._insert_chunk

    async def insert(self, conn, chunk, embedding, space_id):
        if only in chunk.text:
            raise error
        return await real(self, conn, chunk, embedding, space_id)

    monkeypatch.setattr(ingestion.IngestionPipeline, "_insert_chunk", insert)


_LOST = [
    pytest.param(
        psycopg.errors.AdminShutdown("terminating connection due to administrator command"),
        id="ended-by-the-server",
    ),
    pytest.param(
        psycopg.OperationalError("the connection is lost"),
        id="not-reached",
    ),
    pytest.param(PoolTimeout("couldn't get a connection after 30.00 sec"), id="no-connection"),
]


class TestTheDatabaseGoesAway:
    @pytest.mark.parametrize("error", _LOST)
    async def test_a_single_upload_answers_503(self, client, auth_headers, monkeypatch, error):
        _break_insert(monkeypatch, error)

        r = await _single(client, auth_headers, "away.md", "# A\n\nBREAK here", "br-503")

        assert r.status_code == 503, r.text
        assert r.json() == {"detail": USUAL}
        assert r.headers["Retry-After"] == "5"
        assert r.headers["X-Request-ID"]

    @pytest.mark.parametrize("error", _LOST)
    async def test_a_batch_names_the_file_it_hit(self, client, auth_headers, monkeypatch, error):
        space = f"br-hit-{type(error).__name__.lower()}"
        files = [
            _md("a.md", "# A\n\nfine"),
            _md("b.md", "# B\n\nBREAK here"),
            _md("c.md", "# C\n\nalso fine"),
        ]
        with monkeypatch.context() as patch:
            _break_insert(patch, error)
            r = await _batch(client, auth_headers, files, space)

        assert r.status_code == 200, r.text
        body = r.json()
        assert [(f["stored"], f["error"]) for f in body["files"]] == [
            (True, None),
            (False, UNAVAILABLE),
            (True, None),
        ]
        assert [sf for sf, _ in await _rows(space)] == ["a.md", "c.md"]

        again = (await _batch(client, auth_headers, files, space)).json()

        assert [(f["stored"], f["chunks_created"]) for f in again["files"]] == [
            (False, 0),
            (True, 1),
            (False, 0),
        ]
        assert [sf for sf, _ in await _rows(space)] == ["a.md", "b.md", "c.md"]

    async def test_another_database_error_keeps_its_answer(self, client, auth_headers, monkeypatch):
        _break_insert(monkeypatch, psycopg.errors.QueryCanceled("the statement was canceled"))

        r = await _single(client, auth_headers, "note.md", "# N\n\nBREAK here", "br-other")

        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "Could not ingest note.md: the statement was canceled"


@pytest.mark.usefixtures("own_pool")
class TestTwoUploadsAtOnce:
    async def test_every_part_is_stored_and_counted_once(self, client, auth_headers):
        await client.post("/api/spaces", json={"name": "br-pairs"}, headers=auth_headers)
        for round_no in range(10):
            files = [_md(f"r{round_no}-{i}.md", f"# R\n\nround {round_no} file {i}") for i in "abc"]

            answers = await asyncio.gather(
                _batch(client, auth_headers, files, "br-pairs"),
                _batch(client, auth_headers, files, "br-pairs"),
            )

            assert [a.status_code for a in answers] == [200, 200], round_no
            one, two = (a.json() for a in answers)
            for first, second in zip(one["files"], two["files"], strict=True):
                assert first["stored"] != second["stored"], round_no
                assert first["chunks_created"] + second["chunks_created"] == 1, round_no
            assert one["chunks_created"] + two["chunks_created"] == 3, round_no
        row = await fetch_one(
            """SELECT count(*) AS n FROM chunks c JOIN memory_spaces ms ON ms.id = c.space_id
               WHERE ms.name = 'br-pairs'"""
        )
        assert row["n"] == 30


async def _wait_for_a_lock() -> None:
    for _ in range(500):
        row = await fetch_one(
            """SELECT count(*) AS n FROM pg_stat_activity
               WHERE datname = current_database() AND wait_event_type = 'Lock'"""
        )
        if row["n"]:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the second upload never waited for the first")


@pytest.mark.usefixtures("own_pool")
class TestTheSameFileOverlaps:
    @pytest.mark.parametrize("first_commits", [True, False], ids=["commits", "rolls-back"])
    async def test_the_second_upload_sees_how_the_first_ended(
        self, client, auth_headers, monkeypatch, first_commits
    ):
        space = f"br-overlap-{int(first_commits)}"
        await execute_query("INSERT INTO memory_spaces (name) VALUES (%s)", (space,))
        real = ingestion.IngestionPipeline._insert_chunk
        inserted, release = asyncio.Event(), asyncio.Event()

        async def insert(self, conn, chunk, embedding, space_id):
            held = not inserted.is_set()
            result = await real(self, conn, chunk, embedding, space_id)
            if held:
                inserted.set()
                await release.wait()
                if not first_commits:
                    raise RuntimeError("stopped before the commit")
            return result

        monkeypatch.setattr(ingestion.IngestionPipeline, "_insert_chunk", insert)
        files = [_md("same.md", "# Same\n\none text")]
        first = asyncio.create_task(_batch(client, auth_headers, files, space))
        await inserted.wait()
        second = asyncio.create_task(_batch(client, auth_headers, files, space))
        await _wait_for_a_lock()
        release.set()
        one, two = (await first).json(), (await second).json()

        assert one["files"][0]["stored"] is first_commits
        assert two["files"][0]["stored"] is not first_commits
        assert two["files"][0]["error"] is None
        assert _counts(two) == ((0, 1, 0) if first_commits else (1, 0, 0))
        assert [sf for sf, _ in await _rows(space)] == ["same.md"]

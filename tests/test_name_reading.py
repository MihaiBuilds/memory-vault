"""
Finding names in a text: pieces, cuts, links, turns and the time limit.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import threading
import time
import uuid

import pytest

from memory_vault.extraction import spacy_extractor as extractor
from memory_vault.extraction.spacy_extractor import (
    Entity,
    extract_entities,
    extract_relationships,
)

PARTIAL = "Only the first part was read for names. The whole text is stored and can be searched."


class _Span:
    def __init__(self, match: re.Match, label: str = "PERSON") -> None:
        self.text = match.group(0)
        self.start_char, self.end_char = match.span()
        self.label_ = label


class _Doc:
    def __init__(self, text: str) -> None:
        self.ents = [_Span(m) for m in re.finditer(r"Q[a-z]*", text)]
        self.noun_chunks: list = []


class _FakeNlp:
    """Stands in for the spaCy pipeline: every word that starts with Q is a person."""

    def __init__(self, seconds: float = 0.0) -> None:
        self.seconds = seconds
        self.running = 0
        self.most_at_once = 0
        self.texts: list[str] = []
        self.fail_on: str | None = None
        self.hold: threading.Event | None = None
        self.started = threading.Event()
        self._lock = threading.Lock()

    def __call__(self, text: str) -> _Doc:
        with self._lock:
            self.running += 1
            self.most_at_once = max(self.most_at_once, self.running)
            self.texts.append(text)
        self.started.set()
        try:
            if self.hold is not None:
                self.hold.wait(10)
            time.sleep(self.seconds)
            if self.fail_on and self.fail_on in text:
                raise RuntimeError("made-up reading fault")
            return _Doc(text)
        finally:
            with self._lock:
                self.running -= 1


@pytest.fixture
def fake_nlp(monkeypatch):
    nlp = _FakeNlp()
    monkeypatch.setattr(extractor, "_get_nlp", lambda: nlp)
    return nlp


def _small_pieces(monkeypatch, size: int) -> None:
    monkeypatch.setattr(extractor, "MAX_PIECE_CHARS", size, raising=False)


def _people(names: list[str], start: int, step: int = 4) -> list[Entity]:
    return [
        Entity(name, "Person", start + i * step, start + i * step + 2)
        for i, name in enumerate(names)
    ]


def _pairs(relationships) -> set[frozenset[str]]:
    return {frozenset((r.source_name.lower(), r.target_name.lower())) for r in relationships}


# Lines of 39 characters and a full stop: with pieces of 40, one line is one piece.
def _lines(count: int) -> str:
    return "".join("x" * 38 + ".\n" for _ in range(count))


class TestLinkShares:
    def test_neighbours_are_paired_first(self, monkeypatch):
        monkeypatch.setattr(extractor, "MAX_LINKS", 3, raising=False)
        entities = _people(["a1", "b1", "c1", "d1"], 0)

        links = extract_relationships(entities, "x" * 40)

        assert _pairs(links) == {
            frozenset(("a1", "b1")),
            frozenset(("b1", "c1")),
            frozenset(("c1", "d1")),
        }

    def test_an_unused_share_goes_to_the_later_pieces(self, monkeypatch):
        _small_pieces(monkeypatch, 40)
        monkeypatch.setattr(extractor, "MAX_LINKS", 10, raising=False)
        entities = _people(["a1", "b1"], 0) + _people([f"n{i}" for i in range(8)], 40)

        links = extract_relationships(entities, _lines(2))

        assert len(links) == 10
        assert frozenset(("a1", "b1")) in _pairs(links)

    def test_a_share_never_goes_back_to_an_earlier_piece(self, monkeypatch):
        _small_pieces(monkeypatch, 40)
        monkeypatch.setattr(extractor, "MAX_LINKS", 10, raising=False)
        entities = _people([f"n{i}" for i in range(8)], 0) + _people(["a1", "b1"], 40)

        links = extract_relationships(entities, _lines(2))

        assert len(links) == 6  # 5 for the first piece, 1 pair in the second

    def test_a_pair_from_an_earlier_piece_costs_nothing(self, monkeypatch):
        _small_pieces(monkeypatch, 40)
        monkeypatch.setattr(extractor, "MAX_LINKS", 6, raising=False)
        entities = _people(["a1", "b1", "c1"], 0) + _people(["C1", "B1", "A1", "d1"], 40)

        links = extract_relationships(entities, _lines(2))

        assert len(links) == 6
        assert len(_pairs(links)) == 6

    def test_links_join_names_in_the_same_piece_only(self, monkeypatch):
        _small_pieces(monkeypatch, 40)
        entities = _people(["a1", "b1"], 0) + _people(["c1", "d1"], 40)

        links = extract_relationships(entities, _lines(2))

        assert _pairs(links) == {frozenset(("a1", "b1")), frozenset(("c1", "d1"))}

    def test_many_names_give_at_most_the_limit_quickly(self):
        names = [f"name{i}" for i in range(50_000)]
        entities = [Entity(n, "Person", i * 10, i * 10 + 5) for i, n in enumerate(names)]
        text = "word word " * 50_000

        began = time.perf_counter()
        links = extract_relationships(entities, text)

        assert time.perf_counter() - began < 2
        assert len(links) <= 100_000
        assert len(_pairs(links)) == len(links)

    def test_the_same_names_in_every_piece_are_paired_quickly(self):
        entities = [Entity(f"name{i % 2_000}", "Person", i * 5, i * 5 + 4) for i in range(200_000)]
        text = "word " * 200_000

        began = time.perf_counter()
        links = extract_relationships(entities, text)

        assert time.perf_counter() - began < 2
        assert len(links) == 100_000
        assert len(_pairs(links)) == 100_000


class TestPieces:
    def test_pieces_are_bounded_cover_the_text_and_end_at_a_boundary(self, fake_nlp):
        r = random.Random(7)
        text = "".join(r.choice(["word ", "word. ", "Qab ", "\n", "\n\n"]) for _ in range(20_000))

        extract_entities(text)

        assert "".join(fake_nlp.texts) == text
        assert max(len(p) for p in fake_nlp.texts) <= 10_000
        assert all(p[-1].isspace() for p in fake_nlp.texts[:-1])

    def test_a_saved_offset_is_the_place_in_the_whole_text(self, fake_nlp):
        text = "Qanna met. " * 3_000

        entities = extract_entities(text)

        assert len(entities) == 3_000
        assert all(text[e.start : e.end] == e.name for e in entities)

    def test_a_long_run_is_cut_and_a_name_that_touches_a_cut_is_dropped(self, fake_nlp):
        # One run of 450 characters: the cuts are at 200 and 400.
        run = "-" * 197 + "Qab" + "-" * 10 + "Qcd" + "-" * 187 + "Qefgh" + "-" * 45
        assert len(run) == 450
        text = f"Qstart {run} Qend"

        entities = extract_entities(text)

        assert [e.name for e in entities] == ["Qstart", "Qcd", "Qend"]
        assert all(text[e.start : e.end] == e.name for e in entities)
        assert max(len(word) for piece in fake_nlp.texts for word in piece.split()) <= 200

    def test_seen_twice_is_counted_over_all_pieces(self, monkeypatch):
        _small_pieces(monkeypatch, 40)
        text = "The blue engine stopped yesterday.\nThe blue engine started again today."

        names = [e.name.lower() for e in extract_entities(text)]

        assert names.count("the blue engine") == 2


class TestOneNameThatTheIndexCannotHold:
    async def test_the_other_names_are_saved(self):
        from memory_vault.extraction.graph_writer import write_graph_for_chunk
        from memory_vault.extraction.spacy_extractor import Relationship
        from memory_vault.models.db import execute_query, fetch_one

        chunk_id = str(uuid.uuid4())
        await execute_query(
            "INSERT INTO chunks (id, space_id, content, chunk_index) VALUES (%s, 1, 'x', 0)",
            (chunk_id,),
        )
        r = random.Random(3)
        long_name = "".join(r.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(9_000))
        entities = [
            Entity("Ada", "Person", 0, 3),
            Entity(long_name, "Person", 4, 9_004),
            Entity("Grace", "Person", 9_005, 9_010),
        ]
        links = [
            Relationship("Ada", "Grace", "related_to"),
            Relationship("Ada", long_name, "related_to"),
        ]

        await write_graph_for_chunk(chunk_id, 1, entities, links)

        row = await fetch_one(
            """SELECT (SELECT count(*) FROM entity_mentions WHERE chunk_id = %s) AS mentions,
                      (SELECT count(*) FROM relationships WHERE chunk_id = %s) AS links""",
            (chunk_id, chunk_id),
        )
        assert (row["mentions"], row["links"]) == (2, 1)


async def _mentions(chunk_id: str) -> int:
    from memory_vault.models.db import fetch_one

    row = await fetch_one(
        "SELECT count(*) AS n FROM entity_mentions WHERE chunk_id = %s", (chunk_id,)
    )
    return row["n"]


async def _store(text: str) -> str:
    from memory_vault.services.ingestion import ingest_text

    return await ingest_text(text)


class TestTurns:
    async def test_two_pieces_are_never_read_together(self, fake_nlp, monkeypatch):
        _small_pieces(monkeypatch, 40)
        fake_nlp.seconds = 0.02

        ids = await asyncio.gather(*[_store(("Qab " * 9 + "\n") * 4) for _ in range(5)])

        assert fake_nlp.most_at_once == 1
        assert [await _mentions(i) for i in ids] == [36] * 5

    async def test_texts_take_turns_piece_by_piece(self, fake_nlp, monkeypatch):
        _small_pieces(monkeypatch, 40)
        fake_nlp.seconds = 0.05
        long = asyncio.create_task(_store(("Qlong " * 6 + "\n") * 20))
        await asyncio.to_thread(fake_nlp.started.wait, 10)

        await _store("Qshort")

        assert not long.done()
        await long

    async def test_a_caller_that_leaves_keeps_the_turn_until_the_piece_ends(
        self, fake_nlp, monkeypatch
    ):
        _small_pieces(monkeypatch, 40)
        fake_nlp.hold = threading.Event()
        first = asyncio.create_task(_store(("Qab " * 9 + "\n") * 4))
        await asyncio.to_thread(fake_nlp.started.wait, 10)

        first.cancel()
        second = asyncio.create_task(_store("Qcd"))
        await asyncio.sleep(0.5)
        assert not second.done()
        fake_nlp.hold.set()

        assert await _mentions(await second) == 1
        assert fake_nlp.most_at_once == 1
        with pytest.raises(asyncio.CancelledError):
            await first

    async def test_a_caller_that_leaves_while_waiting_takes_no_turn(self, fake_nlp):
        fake_nlp.hold = threading.Event()
        first = asyncio.create_task(_store("Qab"))
        await asyncio.to_thread(fake_nlp.started.wait, 10)
        second = asyncio.create_task(_store("Qcd"))
        await asyncio.sleep(0.3)

        second.cancel()
        third = asyncio.create_task(_store("Qef"))
        fake_nlp.hold.set()

        assert await _mentions(await first) == 1
        assert await _mentions(await third) == 1
        assert fake_nlp.texts == ["Qab", "Qef"]

    async def test_an_error_in_a_piece_frees_the_turn(self, fake_nlp):
        fake_nlp.fail_on = "Qbad"

        bad = await asyncio.wait_for(_store("Qbad"), 10)
        good = await asyncio.wait_for(_store("Qgood"), 10)

        assert (await _mentions(bad), await _mentions(good)) == (0, 1)


class TestTheTimeLimit:
    """With no time at all, only the first piece is read."""

    TEXT = "Qab met here.\n" * 2 + "Qcd met there.\n" * 4

    @pytest.fixture(autouse=True)
    def _no_time(self, fake_nlp, monkeypatch):
        _small_pieces(monkeypatch, 40)
        monkeypatch.setattr(extractor, "READ_SECONDS", 0.0, raising=False)

    async def test_what_was_found_is_saved_and_one_line_is_logged(self, caplog):
        with caplog.at_level(logging.INFO):
            chunk_id = await _store(self.TEXT)

        assert await _mentions(chunk_id) == 2
        lines = [r.getMessage() for r in caplog.records if chunk_id in r.getMessage()]
        assert len(lines) == 1
        assert f"of {len(self.TEXT)} characters" in lines[0]

    async def test_rest_text_and_upload_say_so(self, client, auth_headers):
        r = await client.post("/api/ingest/text", headers=auth_headers, json={"text": self.TEXT})
        assert r.json()["message"] == f"Text stored successfully. {PARTIAL}"

        r = await client.post(
            "/api/ingest/file", headers=auth_headers, files={"file": ("a.txt", self.TEXT)}
        )
        assert r.json()["message"] == f"Ingested 1 chunks from a.txt. {PARTIAL}"

    async def test_a_batch_says_so_for_that_file(self, client, auth_headers):
        r = await client.post(
            "/api/ingest/files",
            headers=auth_headers,
            files=[("files", ("long.txt", self.TEXT)), ("files", ("short.txt", "Qef"))],
        )

        assert [f["note"] for f in r.json()["files"]] == [PARTIAL, None]

    async def test_mcp_remember_and_both_moves_say_so(self, client, auth_headers):
        from memory_vault.mcp.server import move_memory, remember
        from memory_vault.services.spaces import ensure_space

        await ensure_space("elsewhere")
        stored = json.loads(await remember(self.TEXT))
        assert stored["message"] == f"Memory stored successfully. {PARTIAL}"

        moved = json.loads(await move_memory(stored["chunk_id"], "elsewhere"))
        assert moved["message"] == f"Memory moved from 'default' to 'elsewhere'. {PARTIAL}"

        r = await client.post(
            f"/api/chunks/{stored['chunk_id']}/move",
            headers=auth_headers,
            json={"target_space": "default"},
        )
        assert r.json()["message"] == f"Memory moved from 'elsewhere' to 'default'. {PARTIAL}"

    async def test_the_command_line_says_so_on_a_line_of_its_own(
        self, tmp_path, capsys, monkeypatch
    ):
        from memory_vault import cli
        from memory_vault.models import db

        async def keep_open():
            return None

        monkeypatch.setattr(db, "close_pool", keep_open)
        path = tmp_path / "long.txt"
        path.write_text(self.TEXT)

        await cli._cmd_ingest(str(path), "default")

        assert capsys.readouterr().out.splitlines() == [
            "Ingested: 1 chunks created, 0 failed",
            PARTIAL,
        ]

    async def test_a_text_that_is_read_whole_says_nothing_more(self, client, auth_headers):
        r = await client.post("/api/ingest/text", headers=auth_headers, json={"text": "Qab"})

        assert r.json()["message"] == "Text stored successfully."

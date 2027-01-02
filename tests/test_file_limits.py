"""
Reading files: time, the number of parts, the size of a chunk and of its fields.
"""

from __future__ import annotations

import json
import random
import re
import time

import pytest

from memory_vault.adapters import base
from memory_vault.adapters.claude import ClaudeJsonAdapter
from memory_vault.adapters.markdown import MarkdownAdapter
from memory_vault.adapters.plaintext import PlainTextAdapter

TOO_MANY_PARTS = "This file has too many parts. Split it into smaller files."
ADAPTERS = [PlainTextAdapter, MarkdownAdapter]


def _seconds(adapter, text: str) -> float:
    began = time.perf_counter()
    try:
        adapter().parse(text, "f")
    except ValueError as refused:  # over the number of parts, after reading that far
        assert str(refused) == TOO_MANY_PARTS
    return time.perf_counter() - began


class TestReadingTime:
    @pytest.mark.parametrize("adapter", ADAPTERS)
    @pytest.mark.parametrize("line", ["\n", "   \n", "---\n", "***\n", "- - -\n", "** \n"])
    def test_many_lines_of_one_kind_are_read_in_time(self, adapter, line):
        def text(lines: int) -> str:
            return "a" + line * lines + "a"

        assert _seconds(adapter, text(30_000)) < 0.5
        assert _seconds(adapter, text(1_000_000)) < 2 * max(1, len(line) // 2)


def _markdown(parts: int) -> str:
    return "a\n---\n" * parts


def _plain(parts: int) -> str:
    return "a\n\n---\n\n" * (parts - 1) + "a"


def _chat(parts: int) -> str:
    return json.dumps({"chat_messages": [{"text": "a"}] * parts})


PARTS = [
    (MarkdownAdapter, _markdown),
    (MarkdownAdapter, lambda n: "# a\n" * n),
    (PlainTextAdapter, _plain),
    (ClaudeJsonAdapter, _chat),
]


class TestNumberOfParts:
    @pytest.mark.parametrize("adapter,make", PARTS)
    def test_the_limit_is_accepted_and_one_more_is_refused(self, adapter, make):
        adapter().parse(make(100_000), "f")
        with pytest.raises(ValueError, match=re.escape(TOO_MANY_PARTS)):
            adapter().parse(make(100_001), "f")

    def test_parts_are_counted_while_the_file_is_read(self):
        text = "# a\n" * 3_000_000

        began = time.perf_counter()
        with pytest.raises(ValueError, match=re.escape(TOO_MANY_PARTS)):
            MarkdownAdapter().parse(text, "f")

        assert time.perf_counter() - began < 2

    def test_rule_lines_with_nothing_between_them_are_not_parts(self):
        assert MarkdownAdapter().parse("---\n" * 150_000, "f") == []


class TestSizeOfAChunk:
    @pytest.mark.parametrize("adapter", ADAPTERS)
    def test_a_chunk_of_the_limit_stays_one_and_one_more_gives_two(self, adapter):
        assert len(adapter().parse("a" * 1_000_000, "f")) == 1

        chunks = adapter().parse("a" * 1_000_001, "f")

        assert [len(c.text) for c in chunks] == [1_000_000, 1]
        assert [c.chunk_index for c in chunks] == [0, 1]

    def test_the_cut_chunks_are_the_whole_text(self):
        text = "{" + '"k":1,' * 400_000 + '"z":2}'

        chunks = PlainTextAdapter().parse(text, "f")

        assert max(len(c.text) for c in chunks) <= 1_000_000
        assert "".join(c.text for c in chunks) == text

    def test_a_chat_message_over_the_limit_is_cut(self):
        export = json.dumps({"chat_messages": [{"text": "a" * 2_500_000}]})

        chunks = ClaudeJsonAdapter().parse(export, "f")

        assert [len(c.text) for c in chunks] == [1_000_000, 1_000_000, 500_000]

    def test_a_cut_piece_of_only_white_space_is_not_stored(self):
        text = "a" * 999_999 + " " * 1_000_002 + "b"

        chunks = PlainTextAdapter().parse(text, "f")

        assert all(c.text.strip() for c in chunks)
        assert "".join(c.text for c in chunks).split() == text.split()


class TestLengthOfStoredFields:
    def test_a_heading(self):
        chunks = MarkdownAdapter().parse("# " + "h" * 5_000 + "\n\nbody", "f")

        assert chunks[0].metadata["heading"] == "h" * 1_000

    def test_a_title_an_id_and_a_sender(self):
        export = json.dumps(
            {
                "uuid": "i" * 5_000,
                "name": "n" * 5_000,
                "chat_messages": [{"text": "hello", "sender": "s" * 5_000}],
            }
        )

        (chunk,) = ClaudeJsonAdapter().parse(export, "f")

        assert chunk.metadata["conversation_id"] == "i" * 1_000
        assert chunk.metadata["conversation_title"] == "n" * 1_000
        assert chunk.speaker == "s" * 1_000


class TestTheSameChunksAsTheRulesDescribe:
    """A rule line is three or more of one mark, with white space around it."""

    PLAIN_RULE = re.compile(r"\n\s*---+\s*\n")
    MARKDOWN_RULE = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$", re.MULTILINE)

    @staticmethod
    def _texts(seed: int):
        r = random.Random(seed)
        marks = ["a", "b", " ", " ", "\n", "\n", "\n", "\t", "-", "*", "_", "---", "***", "___"]
        for _ in range(10_000):
            yield "".join(r.choice(marks) for _ in range(r.randint(0, 40)))

    def test_plain_text_is_split_at_the_same_places(self):
        from memory_vault.adapters.plaintext import _sections

        for text in self._texts(1):
            assert list(_sections(text)) == self.PLAIN_RULE.split(text), repr(text)

    def test_markdown_is_split_at_the_same_places(self):
        from memory_vault.adapters.markdown import _split_on_hr

        for text in self._texts(2):
            expected = [p for p in self.MARKDOWN_RULE.split(text) if p.strip()]
            assert [p for p in _split_on_hr(text) if p.strip()] == expected, repr(text)


def _files(name: str, text: str):
    return ("files", (name, text))


async def _count() -> int:
    from memory_vault.models.db import fetch_one

    return (await fetch_one("SELECT count(*) AS n FROM chunks"))["n"]


class TestARefusedFile:
    @pytest.fixture(autouse=True)
    def _low_limit(self, monkeypatch):
        monkeypatch.setattr(base, "MAX_PARTS", 3, raising=False)

    async def test_single_upload(self, client, auth_headers):
        r = await client.post(
            "/api/ingest/file", headers=auth_headers, files={"file": ("a.md", _markdown(4))}
        )

        assert (r.status_code, r.json()) == (422, {"detail": TOO_MANY_PARTS})
        assert "retry-after" not in r.headers
        assert await _count() == 0

    async def test_a_batch_stores_the_other_files(self, client, auth_headers):
        r = await client.post(
            "/api/ingest/files",
            headers=auth_headers,
            files=[_files("a.md", _markdown(4)), _files("b.md", "fine")],
        )

        assert [f["error"] for f in r.json()["files"]] == [TOO_MANY_PARTS, None]
        assert await _count() == 1

    async def test_the_command_line(self, tmp_path, capsys, monkeypatch):
        from memory_vault import cli
        from memory_vault.models import db

        async def keep_open():
            return None

        monkeypatch.setattr(db, "close_pool", keep_open)
        path = tmp_path / "a.md"
        path.write_text(_markdown(4))

        with pytest.raises(SystemExit) as end:
            await cli._cmd_ingest(str(path), "default")

        assert end.value.code == 1
        assert capsys.readouterr().out.splitlines()[1].endswith(f"a.md: {TOO_MANY_PARTS}")


class TestEmbeddingAFile:
    async def test_at_most_a_million_characters_are_embedded_at_a_time(
        self, client, auth_headers, monkeypatch
    ):
        from memory_vault.services import ingestion

        calls: list[list[int]] = []

        def spy(texts, **_kwargs):
            calls.append([len(t) for t in texts])
            return [[0.1] * 384 for _ in texts]

        monkeypatch.setattr(ingestion, "embed_batch", spy)
        text = ("x" * 400_000 + "\n\n---\n\n") * 6

        r = await client.post(
            "/api/ingest/file", headers=auth_headers, files={"file": ("a.txt", text)}
        )

        assert r.json()["chunks_created"] == 6
        assert max(sum(c) for c in calls) <= 1_000_000
        assert sum(len(c) for c in calls) == 6

    async def test_one_batch_of_the_model_is_embedded_at_a_time(
        self, client, auth_headers, monkeypatch
    ):
        from memory_vault.config import settings
        from memory_vault.services import ingestion

        calls: list[int] = []

        def spy(texts, **_kwargs):
            calls.append(len(texts))
            return [[0.1] * 384 for _ in texts]

        monkeypatch.setattr(ingestion, "embed_batch", spy)
        parts = 2 * settings.embedding_batch_size + 1
        text = "".join(f"A short part, number {i}.\n\n---\n\n" for i in range(parts))

        r = await client.post(
            "/api/ingest/file", headers=auth_headers, files={"file": ("a.md", text)}
        )

        assert r.json()["chunks_created"] == parts
        assert max(calls) <= settings.embedding_batch_size
        assert sum(calls) == parts

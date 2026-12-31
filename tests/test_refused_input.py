"""
Wrong input gets a clear error, never a server error, and leaves nothing behind.
"""

from __future__ import annotations

import argparse
import json
import logging

import pytest
import pytest_asyncio
from mcp.server.mcpserver.exceptions import ToolError

from memory_vault import cli
from memory_vault.api.routers import chat as chat_router
from memory_vault.api.routers import ingest as ingest_router
from memory_vault.mcp import server as mcp_server
from memory_vault.models import db as db_mod
from memory_vault.models.db import execute_query, fetch_all, fetch_one

SPACE = "refused-new"
BAD = {"nul": "a\x00b", "half": "a\ud800b"}
DEAD_LLM = "http://127.0.0.1:1"
NOT_STORABLE = "must not contain a NUL character or half a character."
WHITE_SPACE = [" ", "   ", "\t", "\u00a0", " \t\u00a0"]


@pytest_asyncio.fixture(autouse=True)
async def _no_new_space():
    async def remove() -> None:
        await execute_query(
            "DELETE FROM chunks WHERE space_id IN (SELECT id FROM memory_spaces WHERE name = %s)",
            (SPACE,),
            commit=True,
        )
        await execute_query("DELETE FROM memory_spaces WHERE name = %s", (SPACE,), commit=True)

    await remove()
    yield
    await remove()


async def _chunks() -> int:
    return (await fetch_one("SELECT count(*) AS n FROM chunks"))["n"]


async def _space_names() -> set[str]:
    return {r["name"] for r in await fetch_all("SELECT name FROM memory_spaces")}


async def _nothing_stored(spaces_before: set[str]) -> None:
    assert await _chunks() == 0
    assert await _space_names() == spaces_before


async def _raw(client, path, content, headers, content_type="application/json"):
    return await client.post(
        path, content=content, headers={**headers, "Content-Type": content_type}
    )


async def _json(client, path, body, headers):
    """Post `body` with JSON escapes, so half a character reaches the server."""
    return await _raw(client, path, json.dumps(body).encode("ascii"), headers)


def _clean_answer(r, status: int = 422) -> None:
    assert r.status_code == status, (r.status_code, r.text)
    for database_word in ("psycopg", "PostgreSQL", "SELECT", "relation"):
        assert database_word not in r.text


def _multipart(fields: list[tuple[str, str | None, bytes]]) -> tuple[bytes, str]:
    """A multipart body as written, with no escaping of names or file names."""
    boundary = "refused-input-boundary"
    body = b""
    for name, filename, content in fields:
        disposition = f'form-data; name="{name}"'
        if filename is not None:
            disposition += f'; filename="{filename}"'
        body += (
            f"--{boundary}\r\nContent-Disposition: {disposition}\r\n\r\n".encode()
            + content
            + b"\r\n"
        )
    return body + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


async def _upload(client, headers, fields, path="/api/ingest/file"):
    body, content_type = _multipart(fields)
    return await _raw(client, path, body, headers, content_type)


FILE = ("file", "note.md", b"A short note about Ada.")
FILES = ("files", "note.md", b"A short note about Ada.")
ROUTES = [("/api/ingest/file", FILE), ("/api/ingest/files", FILES)]


def _space(value: bytes | str) -> tuple[str, None, bytes]:
    return ("space", None, value.encode() if isinstance(value, str) else value)


# ---------------------------------------------------------------------------
# NUL and half a character
# ---------------------------------------------------------------------------


class TestRestText:
    @pytest.mark.parametrize("kind", BAD)
    @pytest.mark.parametrize("field", ["text", "space", "source", "speaker"])
    async def test_ingest_text(self, client, auth_headers, field, kind):
        before = await _space_names()
        body = {"text": "Ada", "space": SPACE, field: BAD[kind]}

        r = await _json(client, "/api/ingest/text", body, auth_headers)

        _clean_answer(r)
        assert f"{field} {NOT_STORABLE}" in r.text
        await _nothing_stored(before)

    @pytest.mark.parametrize("kind", BAD)
    async def test_space_description(self, client, auth_headers, kind):
        before = await _space_names()

        r = await _json(
            client, "/api/spaces", {"name": SPACE, "description": BAD[kind]}, auth_headers
        )

        _clean_answer(r)
        assert f"description {NOT_STORABLE}" in r.text
        await _nothing_stored(before)

    @pytest.mark.parametrize("kind", BAD)
    async def test_target_space(self, client, auth_headers, kind):
        path = "/api/chunks/00000000-0000-0000-0000-000000000000/move"

        r = await _json(client, path, {"target_space": BAD[kind]}, auth_headers)

        _clean_answer(r)
        assert f"target_space {NOT_STORABLE}" in r.text

    async def test_the_value_is_not_in_the_answer(self, client, auth_headers):
        body = {"text": "SECRET-TEXT\x00", "space": "default"}

        r = await _json(client, "/api/ingest/text", body, auth_headers)

        assert "SECRET-TEXT" not in r.text

    async def test_since(self, client, auth_headers):
        r = await _json(client, "/api/search", {"query": "Ada", "since": "\ud800"}, auth_headers)

        _clean_answer(r)
        assert "since must not contain half a character." in r.text

    @pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
    @pytest.mark.parametrize("field", ["model", "llm_url", "llm_api_key"])
    async def test_chat_settings_before_any_search(
        self, client, auth_headers, monkeypatch, path, field
    ):
        async def _must_not_search(*a, **kw):
            raise AssertionError("searched")

        monkeypatch.setattr(chat_router, "hybrid_search", _must_not_search)
        body = {"question": "Ada", "llm_url": DEAD_LLM, field: "SECRET\ud800"}

        r = await _json(client, path, body, auth_headers)

        _clean_answer(r)
        assert f"{field} must not contain half a character." in r.text
        assert "SECRET" not in r.text

    @pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
    async def test_half_a_character_in_question_and_history_is_served(
        self, client, auth_headers, path
    ):
        body = {
            "question": "\ud800Ada",
            "history": [{"role": "user", "content": "earlier \udfff"}],
            "llm_url": DEAD_LLM,
        }

        r = await _json(client, path, body, auth_headers)

        assert r.status_code == 200, r.text
        assert "Chat failed" not in r.text


class TestUploadText:
    @pytest.mark.parametrize(("path", "file"), ROUTES)
    async def test_nul_in_space(self, client, auth_headers, path, file):
        before = await _space_names()

        r = await _upload(client, auth_headers, [file, _space("a\x00b")], path)

        _clean_answer(r, 400)
        assert f"space {NOT_STORABLE}" in r.text
        await _nothing_stored(before)

    @pytest.mark.parametrize("filename", ["a\x00b.md", "note.m\x00d"])
    async def test_nul_in_a_file_name(self, client, auth_headers, filename):
        before = await _space_names()

        r = await _upload(client, auth_headers, [("file", filename, b"Ada"), _space(SPACE)])

        _clean_answer(r, 400)
        assert f"file name {NOT_STORABLE}" in r.text
        await _nothing_stored(before)

    async def test_a_bad_file_name_fails_that_file_only(self, client, auth_headers):
        r = await _upload(
            client,
            auth_headers,
            [("files", "bad\x00.md", b"Ada one"), ("files", "good.md", b"Ada two")],
            "/api/ingest/files",
        )

        assert r.status_code == 200, r.text
        assert r.json()["files_succeeded"] == 1
        assert r.json()["files_failed"] == 1
        bad = next(f for f in r.json()["files"] if not f["stored"])
        assert bad["error"] == f"file name {NOT_STORABLE}"
        rows = await fetch_all("SELECT content FROM chunks")
        assert [x["content"] for x in rows] == ["Ada two"]


class TestMcpText:
    @pytest.mark.parametrize("kind", BAD)
    @pytest.mark.parametrize("field", ["text", "space", "source", "speaker"])
    async def test_remember(self, field, kind):
        before = await _space_names()

        with pytest.raises(ToolError) as caught:
            await mcp_server.remember(**{"text": "Ada", field: BAD[kind]})

        assert str(caught.value) == f"{field} {NOT_STORABLE}"
        await _nothing_stored(before)

    @pytest.mark.parametrize("kind", BAD)
    async def test_move_memory(self, kind):
        with pytest.raises(ToolError) as caught:
            await mcp_server.move_memory("00000000-0000-0000-0000-000000000000", BAD[kind])

        assert str(caught.value) == f"target_space {NOT_STORABLE}"

    async def test_recall_since(self):
        with pytest.raises(ToolError) as caught:
            await mcp_server.recall(query="Ada", since="\ud800")

        assert str(caught.value) == "since must not contain half a character."


class TestCliText:
    @pytest.fixture
    def keep_pool(self, monkeypatch):
        async def _noop():
            return None

        monkeypatch.setattr(db_mod, "close_pool", _noop)

    def _one_line(self, stop, capsys, words):
        out = capsys.readouterr()
        assert stop.value.code == 1
        assert (out.out + out.err) == f"{words}\n"

    async def test_ingest_space(self, keep_pool, capsys, tmp_path):
        note = tmp_path / "note.md"
        note.write_text("Ada")
        with pytest.raises(SystemExit) as stop:
            await cli._cmd_ingest(str(note), "a\udcff")

        self._one_line(stop, capsys, f"--space {NOT_STORABLE}")

    async def test_space_description(self, keep_pool, capsys):
        before = await _space_names()
        args = argparse.Namespace(space_cmd="create", name=SPACE, description="a\udcff")
        with pytest.raises(SystemExit) as stop:
            await cli._cmd_space(args)

        self._one_line(stop, capsys, f"--description {NOT_STORABLE}")
        assert await _space_names() == before

    async def test_status_prints_stored_names_safely(self, keep_pool, capsys):
        await execute_query("INSERT INTO memory_spaces (name) VALUES (%s)", ("a\x1b[31m",))
        try:
            await cli._cmd_status()
        finally:
            await execute_query("DELETE FROM memory_spaces WHERE name = %s", ("a\x1b[31m",))

        assert "\x1b" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# No 422 turns into a server error, whatever the body holds
# ---------------------------------------------------------------------------

JSON_ROUTES = [
    "/api/search",
    "/api/chat",
    "/api/chat/stream",
    "/api/ingest/text",
    "/api/spaces",
    "/api/chunks/00000000-0000-0000-0000-000000000000/move",
    "/api/graph/entities/merge",
]


class TestNo422BecomesA500:
    @pytest.mark.parametrize("path", JSON_ROUTES)
    @pytest.mark.parametrize(
        "content",
        [
            b'"\\ud800"',
            b'["\\ud800"]',
            b'{"\\ud800": "\\ud800", "name": 1, "limit": "x", "winner_id": "x"}',
            b'{"\xed\xa0\x80": "\xed\xa0\x80"}',
            b"NaN",
            b'{"x": Infinity}',
            b"[" * 500 + b"]" * 500,
            b"[" * 900 + b"]" * 900,
        ],
        ids=["string", "list", "field-name", "raw-surrogate", "nan", "infinity", "deep", "deeper"],
    )
    async def test_odd_bodies(self, client, auth_headers, path, content):
        r = await _raw(client, path, content, auth_headers)

        _clean_answer(r)

    @pytest.mark.parametrize("path", JSON_ROUTES)
    async def test_another_content_type_that_is_not_utf8(self, client, auth_headers, path):
        r = await _raw(client, path, b"\xff\xfe\x00", auth_headers, "application/octet-stream")

        _clean_answer(r)

    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("/api/search", '{"query": "Ada", "limit": NaN}'),
            ("/api/search", '{"query": "Ada", "ef_search": Infinity}'),
            ("/api/chat", '{"question": "Ada", "limit": -Infinity}'),
            ("/api/chat/stream", '{"question": "Ada", "limit": NaN}'),
        ],
    )
    async def test_not_a_number(self, client, auth_headers, path, body):
        _clean_answer(await _raw(client, path, body.encode(), auth_headers))

    async def test_raw_bytes_answer_like_the_escape(self, client, auth_headers):
        raw = await _raw(client, "/api/ingest/text", b'{"text": "a\xed\xa0\x80"}', auth_headers)
        escape = await _raw(client, "/api/ingest/text", b'{"text": "a\\ud800"}', auth_headers)

        assert raw.status_code == escape.status_code == 422
        assert raw.json() == escape.json()


# ---------------------------------------------------------------------------
# Text of only white space
# ---------------------------------------------------------------------------


class TestOnlyWhiteSpace:
    @pytest.mark.parametrize("text", WHITE_SPACE)
    async def test_rest(self, client, auth_headers, text):
        before = await _space_names()

        r = await client.post(
            "/api/ingest/text", json={"text": text, "space": SPACE}, headers=auth_headers
        )

        _clean_answer(r)
        assert "text must contain something other than white space." in r.text
        await _nothing_stored(before)

    @pytest.mark.parametrize("text", WHITE_SPACE)
    async def test_remember(self, text):
        with pytest.raises(ToolError) as caught:
            await mcp_server.remember(text)

        assert str(caught.value) == "text must contain something other than white space."
        assert await _chunks() == 0

    async def test_text_is_stored_as_sent(self, client, auth_headers):
        await client.post("/api/ingest/text", json={"text": "  a  "}, headers=auth_headers)
        await mcp_server.remember("  b  ")

        rows = await fetch_all("SELECT content FROM chunks ORDER BY content")
        assert [r["content"] for r in rows] == ["  a  ", "  b  "]


# ---------------------------------------------------------------------------
# Numbers, ids, dates
# ---------------------------------------------------------------------------

OFFSET_LISTS = ["/api/chunks", "/api/graph/entities", "/api/graph/relationships"]
TOP = 2_147_483_647
EXTREME = ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"]


class TestNumbersIdsDates:
    @pytest.mark.parametrize("path", OFFSET_LISTS)
    async def test_the_largest_offset(self, client, auth_headers, path):
        ok = await client.get(f"{path}?offset={TOP}", headers=auth_headers)
        over = await client.get(f"{path}?offset={TOP + 1}", headers=auth_headers)

        assert ok.status_code == 200, ok.text
        assert over.status_code == 422, over.text

    async def test_list_memories_offset(self):
        ok = json.loads(await mcp_server.list_memories(offset=TOP))
        with pytest.raises(ToolError) as over:
            await mcp_server.list_memories(offset=10**30)

        assert ok["status"] == "ok"
        assert ok["memories"] == []
        assert str(over.value) == "offset cannot be larger than 2,147,483,647."

    @pytest.mark.parametrize("value", ["abc", "", "a%00"])
    async def test_entity_id_must_be_an_id(self, client, auth_headers, value):
        r = await client.get(f"/api/graph/relationships?entity_id={value}", headers=auth_headers)

        assert r.status_code == 422, r.text

    async def test_a_real_entity_id_gives_its_links(self, client, auth_headers):
        rows = []
        for name in ("Ada", "London"):
            row = await db_mod.execute_returning(
                "INSERT INTO entities (name, type, space_id) VALUES (%s, 'Person', 1) RETURNING id",
                (name,),
            )
            rows.append(row["id"])
        await execute_query(
            "INSERT INTO relationships (source_entity_id, target_entity_id, type) "
            "VALUES (%s, %s, 'related_to')",
            (rows[0], rows[1]),
        )

        r = await client.get(f"/api/graph/relationships?entity_id={rows[1]}", headers=auth_headers)

        assert r.status_code == 200, r.text
        assert r.json()["total"] == 1

    @pytest.mark.parametrize("since", EXTREME)
    async def test_a_date_outside_the_possible_dates(self, client, auth_headers, since):
        r = await client.post(
            "/api/search", json={"query": "Ada", "since": since}, headers=auth_headers
        )
        with pytest.raises(ToolError) as answer:
            await mcp_server.recall(query="Ada", since=since)

        assert r.status_code == 400, r.text
        assert "Invalid date" in r.text
        assert "Invalid date" in str(answer.value)

    async def test_an_ordinary_date(self, client, auth_headers):
        r = await client.post(
            "/api/search", json={"query": "Ada", "since": "2026-01-01"}, headers=auth_headers
        )

        assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# Unknown fields
# ---------------------------------------------------------------------------


class TestUnknownFields:
    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("/api/chat", {"question": "Ada", "space": "SECRET"}),
            ("/api/chat/stream", {"question": "Ada", "space": "SECRET"}),
            ("/api/ingest/text", {"text": "Ada", "spaces": "SECRET"}),
        ],
    )
    async def test_json_routes(self, client, auth_headers, path, body):
        before = await _space_names()

        r = await client.post(path, json=body, headers=auth_headers)

        _clean_answer(r)
        unknown = next(k for k in body if k in ("space", "spaces"))
        assert any(unknown in e["loc"] for e in r.json()["detail"]), r.text
        assert "SECRET" not in r.text
        await _nothing_stored(before)

    async def test_fields_inside_history_turns_stay_as_they_are(self, client, auth_headers):
        body = {
            "question": "Ada",
            "history": [{"role": "user", "content": "hi", "extra": 1}],
            "llm_url": DEAD_LLM,
        }

        r = await client.post("/api/chat", json=body, headers=auth_headers)

        assert r.status_code == 200, r.text

    @pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
    @pytest.mark.parametrize(
        "body",
        [
            {"llm_api_key": "SECRET-KEY"},
            {"question": "Ada", "llm_api_key": "SECRET-KEY", "extra": 1},
            {"question": "Ada", "llm_apikey": "SECRET-KEY"},
            {"question": 5, "llm_api_key": "SECRET-KEY"},
            {"question": "Ada", "llm_api_key": ["SECRET-KEY"]},
            ["SECRET-KEY"],
        ],
    )
    async def test_the_model_key_is_never_in_a_422(self, client, auth_headers, path, body):
        r = await client.post(path, json=body, headers=auth_headers)

        _clean_answer(r)
        assert "SECRET-KEY" not in r.text

    @pytest.mark.parametrize(("path", "file"), ROUTES)
    async def test_uploads(self, client, auth_headers, path, file):
        before = await _space_names()
        fields = [file, ("spaces", None, b"SECRET")]

        r = await _upload(client, auth_headers, fields, path)

        _clean_answer(r, 400)
        assert "'spaces'" in r.text
        assert "SECRET" not in r.text
        await _nothing_stored(before)


# ---------------------------------------------------------------------------
# The space when storing, and nothing left behind
# ---------------------------------------------------------------------------


class TestUploadSpace:
    @pytest.mark.parametrize(("path", "file"), ROUTES)
    async def test_an_empty_space_field_is_refused(self, client, auth_headers, path, file):
        before = await _space_names()

        r = await _upload(client, auth_headers, [file, _space("")], path)

        _clean_answer(r, 400)
        assert r.json()["detail"] == "Space name must not be empty."
        await _nothing_stored(before)

    @pytest.mark.parametrize(("path", "file"), ROUTES)
    async def test_no_field_goes_to_default(self, client, auth_headers, path, file):
        r = await _upload(client, auth_headers, [file], path)

        assert r.status_code == 200, r.text
        row = await fetch_one(
            "SELECT ms.name FROM chunks c JOIN memory_spaces ms ON ms.id = c.space_id"
        )
        assert row["name"] == "default"

    @pytest.mark.parametrize(("path", "file"), ROUTES)
    async def test_a_new_name_creates_the_space(self, client, auth_headers, path, file):
        r = await _upload(client, auth_headers, [file, _space(SPACE)], path)

        assert r.status_code == 200, r.text
        assert SPACE in await _space_names()

    @pytest.mark.parametrize(
        ("filename", "content"),
        [("empty.md", b""), ("big.md", b"a" * 2048), ("../bad.md", b"Ada")],
        ids=["empty", "too-large", "bad-name"],
    )
    @pytest.mark.parametrize("path", ["/api/ingest/file", "/api/ingest/files"])
    async def test_a_refused_file_leaves_no_space(
        self, client, auth_headers, monkeypatch, path, filename, content
    ):
        monkeypatch.setattr(ingest_router, "MAX_UPLOAD_BYTES", 1024)
        before = await _space_names()
        field = "file" if path.endswith("file") else "files"

        r = await _upload(client, auth_headers, [(field, filename, content), _space(SPACE)], path)

        if path.endswith("file"):
            assert r.status_code in (400, 413), r.text
        else:
            assert r.json()["files_succeeded"] == 0, r.text
        await _nothing_stored(before)

    async def test_a_batch_of_only_refused_files_leaves_no_space(
        self, client, auth_headers, monkeypatch
    ):
        monkeypatch.setattr(ingest_router, "MAX_UPLOAD_BYTES", 1024)
        before = await _space_names()
        fields = [
            ("files", "empty.md", b""),
            ("files", "big.md", b"a" * 2048),
            ("files", "../bad.md", b"Ada"),
            _space(SPACE),
        ]

        r = await _upload(client, auth_headers, fields, "/api/ingest/files")

        assert r.json()["files_failed"] == 3, r.text
        await _nothing_stored(before)

    @pytest.mark.parametrize(("path", "file"), ROUTES)
    async def test_an_invalid_new_name_leaves_no_temp_file(
        self, client, auth_headers, monkeypatch, tmp_path, path, file
    ):
        monkeypatch.setattr(ingest_router.tempfile, "tempdir", str(tmp_path))
        before = await _space_names()

        r = await _upload(client, auth_headers, [file, _space("Bad Name")], path)

        _clean_answer(r, 400)
        assert list(tmp_path.iterdir()) == []
        await _nothing_stored(before)


# ---------------------------------------------------------------------------
# Twice, retried, and logged
# ---------------------------------------------------------------------------


class TestAgain:
    @pytest.mark.parametrize(
        "wrong",
        [
            {"text": "a\x00"},
            {"text": "a\ud800"},
            {"text": "  "},
            {"space": "a\x00"},
            {"source": "a\ud800"},
            {"speaker": "a\x00"},
        ],
    )
    async def test_a_refused_remember_then_the_corrected_one(self, wrong):
        right = {"text": "Ada retried", "space": "default", "source": "s", "speaker": "human"}

        refusals = []
        for _ in range(2):
            with pytest.raises(ToolError) as caught:
                await mcp_server.remember(**{**right, **wrong})
            refusals.append(str(caught.value))
        fixed = json.loads(await mcp_server.remember(**right))

        first, again = refusals
        assert first == again
        assert first.startswith(f"{next(iter(wrong))} must ")
        assert fixed["stored"] is True
        assert await _chunks() == 1

    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("/api/ingest/text", {"text": "a\x00", "space": SPACE}),
            ("/api/ingest/text", {"text": "Ada", "spaces": SPACE}),
            ("/api/search", {"query": "Ada", "spaces": []}),
        ],
    )
    async def test_the_same_refused_request_twice(self, client, auth_headers, path, body):
        before = await _space_names()

        first = await _json(client, path, body, auth_headers)
        second = await _json(client, path, body, auth_headers)

        assert first.status_code == second.status_code == 422
        assert first.json() == second.json()
        await _nothing_stored(before)

    async def test_no_refused_value_is_logged(self, client, auth_headers, caplog):
        with caplog.at_level(logging.DEBUG, logger="memory_vault"):
            await _json(client, "/api/ingest/text", {"text": "SECRET-A\x00"}, auth_headers)
            await _json(
                client, "/api/search", {"query": "x", "spaces": ["SECRET-B\x00"]}, auth_headers
            )
            await _upload(client, auth_headers, [("file", "SECRET-C\x00.md", b"Ada")])
            with pytest.raises(ToolError):
                await mcp_server.remember("SECRET-D\x00")
            await client.get("/api/chunks?space=SECRET-E%00", headers=auth_headers)

        ours = [r for r in caplog.records if r.name.startswith(("memory_vault", "mcp.memory"))]
        assert "SECRET" not in "\n".join(r.getMessage() for r in ours)


# ---------------------------------------------------------------------------
# Real input still works
# ---------------------------------------------------------------------------

REAL = [
    "Invoice INV-10432 is 1,234.50 RON, due 2026-03-01.",
    "Mâine mergem la piață să cumpărăm brânză și roșii.",
    "Die Straße führt über die Brücke nach München.",
    "今天的会议决定使用混合检索。",
    "The launch went well \U0001f680 and the team celebrated.",
    "\u05e9\u05dc\u05d5\u05dd \u05e2\u05d5\u05dc\u05dd \u0645\u0631\u062d\u0628\u0627",
]


class TestRealInput:
    @pytest.mark.parametrize("text", REAL)
    async def test_it_is_stored_and_found(self, client, auth_headers, text):
        stored = await client.post(
            "/api/ingest/text", json={"text": text, "source": text[:20]}, headers=auth_headers
        )
        found = await client.post("/api/search", json={"query": text}, headers=auth_headers)

        assert stored.status_code == 200, stored.text
        assert [h["content"] for h in found.json()["results"]] == [text]

    @pytest.mark.parametrize("name", ["42", "a-1"])
    async def test_short_space_names(self, client, auth_headers, name):
        try:
            r = await client.post(
                "/api/ingest/text", json={"text": "Ada", "space": name}, headers=auth_headers
            )
            found = await client.post(
                "/api/search", json={"query": "Ada", "spaces": [name]}, headers=auth_headers
            )
        finally:
            await execute_query("DELETE FROM chunks", commit=True)
            await execute_query("DELETE FROM memory_spaces WHERE name = %s", (name,), commit=True)

        assert r.status_code == 200, r.text
        assert found.json()["unknown_spaces"] == []
        assert len(found.json()["results"]) == 1

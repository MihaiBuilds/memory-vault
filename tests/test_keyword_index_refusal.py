"""
A text with too many different words for the keyword index is refused.
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from memory_vault.models.db import fetch_one

REASON = (
    "This text has too many different words for the keyword index. Split it into smaller parts."
)


@pytest.fixture(scope="module")
def words() -> str:
    """About 900,000 characters of codes, every one different, with no white space."""
    text = ",".join(f"q{i:07x}" for i in range(100_000))
    assert len(text) <= 1_000_000
    return text


async def _count() -> int:
    return (await fetch_one("SELECT count(*) AS n FROM chunks"))["n"]


def _as_said(body: object) -> str:
    said = str(body).lower()
    assert "tsvector" not in said and "retry" not in said and "try again" not in said
    return said


class TestEveryWayIn:
    async def test_rest_text(self, client, auth_headers, words):
        r = await client.post("/api/ingest/text", headers=auth_headers, json={"text": words})

        assert (r.status_code, r.json()) == (422, {"detail": REASON})
        assert "retry-after" not in r.headers
        assert await _count() == 0

    async def test_single_upload(self, client, auth_headers, words):
        r = await client.post(
            "/api/ingest/file", headers=auth_headers, files={"file": ("a.txt", words)}
        )

        assert (r.status_code, r.json()) == (422, {"detail": REASON})
        assert "retry-after" not in r.headers
        assert await _count() == 0

    async def test_a_batch_refuses_the_whole_file_and_stores_the_others(
        self, client, auth_headers, words
    ):
        # The first chunk of this file fits, the second does not: nothing of it stays.
        both = "fine words\n\n---\n\n" + words

        r = await client.post(
            "/api/ingest/files",
            headers=auth_headers,
            files=[("files", ("a.txt", both)), ("files", ("b.txt", "other words"))],
        )

        assert [f["error"] for f in r.json()["files"]] == [REASON, None]
        _as_said(r.json())
        assert await _count() == 1

    async def test_mcp(self, words):
        from memory_vault.mcp.server import mcp

        with pytest.raises(ToolError) as refusal:
            await mcp.call_tool("remember", {"text": words})

        assert REASON.lower() in _as_said(refusal.value)
        assert await _count() == 0

    async def test_the_command_line(self, tmp_path, capsys, monkeypatch, words):
        from memory_vault import cli
        from memory_vault.models import db

        async def keep_open():
            return None

        monkeypatch.setattr(db, "close_pool", keep_open)
        path = tmp_path / "a.txt"
        path.write_text(words)

        with pytest.raises(SystemExit) as end:
            await cli._cmd_ingest(str(path), "default")

        output = capsys.readouterr().out
        assert end.value.code == 1
        assert output.splitlines()[1].endswith(f"a.txt: {REASON}")
        _as_said(output)


class TestOnlyThisError:
    async def test_another_program_limit_is_answered_as_before(self, client, auth_headers):
        from memory_vault.models.db import execute_query

        await execute_query(
            """CREATE OR REPLACE FUNCTION mv_test_limit() RETURNS trigger AS $$
               BEGIN RAISE program_limit_exceeded; END $$ LANGUAGE plpgsql"""
        )
        await execute_query(
            """CREATE TRIGGER mv_test_limit BEFORE INSERT ON chunks
               FOR EACH ROW EXECUTE FUNCTION mv_test_limit()"""
        )
        try:
            r = await client.post("/api/ingest/text", headers=auth_headers, json={"text": "x"})
        finally:
            await execute_query("DROP TRIGGER mv_test_limit ON chunks")
            await execute_query("DROP FUNCTION mv_test_limit()")

        assert r.status_code == 503
        assert r.headers["retry-after"] == "5"

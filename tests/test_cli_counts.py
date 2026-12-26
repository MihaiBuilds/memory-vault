"""
What `memory-vault status` and `space list` count, and a search from the command line.

Forgotten memories are left out of the counts, as in `/api/spaces`. A search is
recorded for the search statistics, without its text.
"""

from __future__ import annotations

import argparse

import pytest

from memory_vault import cli
from memory_vault.models import db as db_mod

pytestmark = pytest.mark.asyncio

WORDS = "quartz pineapple lighthouse"


@pytest.fixture
def keep_pool_open(monkeypatch):
    """The commands close the pool; the suite shares one session pool."""

    async def _noop():
        return None

    monkeypatch.setattr(db_mod, "close_pool", _noop)


async def _store(client, headers, text: str, space: str) -> str:
    r = await client.post("/api/ingest/text", json={"text": text, "space": space}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["chunk_id"]


async def _three_with_one_forgotten(client, headers, space: str) -> None:
    ids = [await _store(client, headers, f"{WORDS} note {i}", space) for i in range(3)]
    r = await client.delete(f"/api/chunks/{ids[0]}", headers=headers)
    assert r.status_code == 200, r.text


async def _queries(client, headers) -> int:
    return (await client.get("/api/search/quality", headers=headers)).json()["queries"]


class TestCounts:
    async def test_status_counts_what_is_not_forgotten(
        self, client, auth_headers, keep_pool_open, capsys
    ):
        await _three_with_one_forgotten(client, auth_headers, "cc-status")
        capsys.readouterr()

        await cli._cmd_status()

        lines = capsys.readouterr().out.splitlines()
        assert "Total chunks: 2" in lines
        assert "Forgotten chunks: 1" in lines
        assert "  cc-status: 2 chunks" in lines

    async def test_space_list_agrees_with_the_api(
        self, client, auth_headers, keep_pool_open, capsys
    ):
        await _three_with_one_forgotten(client, auth_headers, "cc-list")
        capsys.readouterr()

        await cli._cmd_space(argparse.Namespace(command="space", space_cmd="list"))

        out = capsys.readouterr().out
        row = next(line for line in out.splitlines() if line.startswith("cc-list "))
        assert row.split()[1] == "2"
        spaces = (await client.get("/api/spaces", headers=auth_headers)).json()["spaces"]
        assert next(s["chunk_count"] for s in spaces if s["name"] == "cc-list") == 2


class TestASearchFromTheCommandLine:
    async def test_it_is_counted_once_and_stored_without_its_text(
        self, client, auth_headers, keep_pool_open, capsys
    ):
        await _store(client, auth_headers, f"{WORDS} reading notes", "cc-search")
        before = await _queries(client, auth_headers)
        capsys.readouterr()

        await cli._cmd_search(WORDS, "cc-search", 5)

        assert "Results: 1 (" in capsys.readouterr().out
        assert await _queries(client, auth_headers) == before + 1
        row = await db_mod.fetch_one(
            """SELECT query_text, result_count, top_similarity, latency_ms,
                      query_log::text AS everything
               FROM query_log ORDER BY created_at DESC LIMIT 1"""
        )
        assert row["query_text"] == ""
        assert row["result_count"] == 1
        assert row["top_similarity"] is not None
        assert row["latency_ms"] is not None
        for word in WORDS.split():
            assert word not in row["everything"]

    async def test_a_rest_search_keeps_its_text(self, client, auth_headers):
        r = await client.post("/api/search", json={"query": WORDS}, headers=auth_headers)

        assert r.status_code == 200, r.text
        rows = await db_mod.fetch_all("SELECT query_text FROM query_log")
        assert [r["query_text"] for r in rows] == [WORDS]

    async def test_results_are_shown_when_the_search_cannot_be_recorded(
        self, client, auth_headers, keep_pool_open, capsys
    ):
        await _store(client, auth_headers, f"{WORDS} reading notes", "cc-norecord")
        capsys.readouterr()
        await db_mod.execute_query("ALTER TABLE query_log RENAME TO query_log_away")
        try:
            await cli._cmd_search(WORDS, "cc-norecord", 5)
        finally:
            await db_mod.execute_query("ALTER TABLE query_log_away RENAME TO query_log")

        out = capsys.readouterr().out
        assert "Results: 1 (" in out
        assert f"{WORDS} reading notes" in out

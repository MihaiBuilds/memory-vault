"""
A lone surrogate in a search query (#299).

A string can hold a code point from U+D800 to U+DFFF that is half of a pair
with no other half after it (category Cs). It reaches Python from a JSON
escape such as "\\ud800" or from a command-line argument with a byte that is
not valid UTF-8. It is not valid text: the embedding tokenizer rejects it, the
keyword bind and the `query_log` insert cannot encode it, and printing it
fails. A lone surrogate counts as a space, as a control character already does,
before both search arms and before logging.
"""

from __future__ import annotations

import json
import logging

import pytest

from memory_vault import cli
from memory_vault.mcp import server as mcp
from memory_vault.models import db as db_mod
from memory_vault.models.db import fetch_all
from memory_vault.services import search as search_mod
from memory_vault.services.search import _build_tsquery, clean_query_text, hybrid_search

QUERIES = ["vector\ud800search", "\udfff", "a\ud83dsearch"]
DEAD_LLM = "http://127.0.0.1:1"


def _body(query: str) -> bytes:
    """A request body that carries `query` as JSON escapes, the way a client sends it."""
    return json.dumps({"query": query}, ensure_ascii=True).encode("ascii")


async def _store() -> None:
    await mcp.remember(text="Vector search finds memories that mean the same thing.")


class TestCleaning:
    def test_a_lone_surrogate_becomes_a_space(self):
        assert clean_query_text("vector\ud800search") == "vector search"
        assert clean_query_text("\udfff") == " "
        assert clean_query_text("a\ud83dsearch") == "a search"

    def test_a_valid_pair_written_as_one_character_is_untouched(self):
        assert clean_query_text("rocket \U0001f680 launch") == "rocket \U0001f680 launch"
        # What a JSON escape pair decodes to.
        assert json.loads('"\\ud83d\\ude80"') == "\U0001f680"
        assert clean_query_text(json.loads('"\\ud83d\\ude80"')) == "\U0001f680"

    def test_ordinary_text_is_untouched(self):
        assert clean_query_text("héllo wörld 日本") == "héllo wörld 日本"

    @pytest.mark.parametrize("query", QUERIES)
    def test_the_keyword_arm_treats_it_as_a_space(self, query):
        terms = _build_tsquery(query)

        assert terms is None or all(not ("\ud800" <= ch <= "\udfff") for ch in terms)
        assert _build_tsquery("vector\ud800search") == "vector search"


class TestHybridSearch:
    @pytest.mark.parametrize("query", QUERIES)
    async def test_it_raises_nothing(self, query):
        await _store()

        results, variations, _ms = await hybrid_search(query)

        assert isinstance(results, list)
        for variation in variations:
            variation.encode("utf-8")  # would raise if a surrogate were left

    async def test_the_first_and_third_still_find_the_matching_chunk(self):
        await _store()

        for query in ("vector\ud800search", "a\ud83dsearch"):
            results, _v, _ms = await hybrid_search(query)
            assert results, query

    async def test_the_keyword_arm_alone_finds_it(self):
        await _store()

        rows = await search_mod._keyword_search("vector\ud800search", "", [], 10)

        assert rows, "the surrogate should split the words, not break the arm"


class TestRestSearch:
    @pytest.mark.parametrize("query", QUERIES)
    async def test_it_answers_and_logs_the_cleaned_text(self, client, auth_headers, caplog, query):
        await _store()

        with caplog.at_level(logging.INFO):
            r = await client.post(
                "/api/search",
                content=_body(query),
                headers={**auth_headers, "Content-Type": "application/json"},
            )

        assert r.status_code == 200, r.text
        rows = await fetch_all("SELECT query_text FROM query_log")
        assert len(rows) == 1
        assert rows[0]["query_text"] == clean_query_text(query)
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert "Failed to log query" not in caplog.text


class TestRestSearchEdges:
    async def test_the_documentation_does_not_show_the_internal_note(self, client):
        r = await client.get("/openapi.json")
        schema = r.json()["components"]["schemas"]["SearchRequest"]
        assert "description" not in schema
        assert "surrogate" not in json.dumps(schema).lower()

    def test_the_length_limit_matches_the_request_model(self):
        from memory_vault.api.routers import search as router_mod
        from memory_vault.api.schemas import SearchRequest

        limits = [
            getattr(m, "max_length", None) for m in SearchRequest.model_fields["query"].metadata
        ]
        assert router_mod.QUERY_MAX_LENGTH in limits

    async def test_text_over_the_limit_is_cleaned_only_as_a_cut_copy_and_rejected_by_length(
        self, client, auth_headers, monkeypatch
    ):
        from memory_vault.api.routers import search as router_mod

        calls = []
        real = router_mod.clean_query_text
        monkeypatch.setattr(router_mod, "clean_query_text", lambda v: calls.append(v) or real(v))
        too_long = "a" * (router_mod.QUERY_MAX_LENGTH * 5)
        r = await client.post(
            "/api/search",
            content=_body(too_long),
            headers={**auth_headers, "Content-Type": "application/json"},
        )
        assert r.status_code == 422
        assert [len(c) for c in calls] == [router_mod.QUERY_MAX_LENGTH + 1]

    async def test_over_the_limit_with_a_lone_surrogate_is_422_not_500(self, client, auth_headers):
        from memory_vault.api.routers import search as router_mod

        too_long = "a" * router_mod.QUERY_MAX_LENGTH + "\ud800" + "b" * 10
        r = await client.post(
            "/api/search",
            content=_body(too_long),
            headers={**auth_headers, "Content-Type": "application/json"},
        )
        assert r.status_code == 422, r.text

    async def test_text_at_the_limit_is_cleaned(self, client, auth_headers, monkeypatch):
        from memory_vault.api.routers import search as router_mod

        calls = []
        real = router_mod.clean_query_text
        monkeypatch.setattr(router_mod, "clean_query_text", lambda v: calls.append(v) or real(v))
        at_limit = "a" * (router_mod.QUERY_MAX_LENGTH - 1) + "\ud800"
        r = await client.post(
            "/api/search",
            content=_body(at_limit),
            headers={**auth_headers, "Content-Type": "application/json"},
        )
        assert r.status_code == 200, r.text
        assert len(calls) == 1


class TestMcpRecall:
    @pytest.mark.parametrize("query", QUERIES)
    async def test_it_answers_and_logs_the_cleaned_text(self, caplog, query):
        await _store()

        with caplog.at_level(logging.INFO):
            reply = json.loads(await mcp.recall(query=query))

        assert reply["status"] == "ok"
        rows = await fetch_all("SELECT query_text FROM query_log")
        assert [r["query_text"] for r in rows] == [clean_query_text(query)]
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


class TestLogQueryOnItsOwn:
    async def test_it_cleans_what_it_is_given(self, caplog):
        with caplog.at_level(logging.INFO):
            await search_mod.log_query("vector\ud800search", None, [], 3)

        rows = await fetch_all("SELECT query_text FROM query_log")
        assert [r["query_text"] for r in rows] == ["vector search"]
        assert "Failed to log query" not in caplog.text


class TestChat:
    """
    `/api/chat` and its streaming route both retrieve through `_retrieve_context`,
    which calls `hybrid_search` with the question. The request model for those two
    routes (`api/schemas.py`) still rejects a lone surrogate before the route runs,
    so a client cannot reach this point with one over HTTP; that gap is listed in
    the pull request. This covers the retrieval they share.
    """

    async def test_the_shared_retrieval_does_not_raise(self):
        from memory_vault.api.routers.chat import _retrieve_context
        from memory_vault.api.schemas import ChatRequest

        await _store()
        # model_construct skips the validation that would reject the string.
        req = ChatRequest.model_construct(
            question="a\ud83dsearch", spaces=None, history=[], limit=5, llm_url=DEAD_LLM
        )

        results, _history, _ms, _unknown = await _retrieve_context(req)

        assert results


class TestCli:
    async def test_search_prints_without_failing(self, monkeypatch, capsys):
        async def _noop():
            return None

        monkeypatch.setattr(db_mod, "close_pool", _noop)
        await _store()

        # A byte that is not valid UTF-8 in argv arrives as a lone surrogate.
        await cli._cmd_search("vector\ud83dsearch", None, 5)

        out = capsys.readouterr().out
        out.encode("utf-8")  # would raise if a surrogate were left in what was printed
        assert "Results:" in out

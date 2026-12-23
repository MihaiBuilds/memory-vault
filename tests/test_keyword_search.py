"""
Keyword arm of hybrid search: exact identifiers, URLs, emails and versions.

These tests call the keyword arm on its own (`_keyword_search`), not
`hybrid_search`: with only a few chunks stored the vector arm returns every
chunk, so a hybrid result would prove nothing about the keyword arm.
"""

from __future__ import annotations

import pytest

from memory_vault.models.db import execute_returning, fetch_one
from memory_vault.services.embedding import embed
from memory_vault.services.search import (
    _build_where_clause,
    _keyword_search,
    hybrid_search,
)


async def _add_chunk(content: str, *, with_embedding: bool = False) -> str:
    row = await fetch_one("SELECT id FROM memory_spaces ORDER BY id LIMIT 1")
    space_id = row["id"]
    vec = str(embed(content)) if with_embedding else None
    chunk = await execute_returning(
        "INSERT INTO chunks (space_id, content, embedding, chunk_index) "
        "VALUES (%s, %s, %s::vector, 0) RETURNING id",
        (space_id, content, vec),
    )
    return str(chunk["id"])


async def _keyword_ids(query: str) -> set[str]:
    where, params = _build_where_clause(None, None)
    rows = await _keyword_search(query, where, params, 30)
    return {str(r["chunk_id"]) for r in rows}


class TestExactTokens:
    @pytest.mark.asyncio
    async def test_identifier_with_underscore_and_slash(self):
        target = await _add_chunk("See src/memory_vault/services/search.py for the keyword arm.")
        await _add_chunk("Unrelated note about the weather in Cluj.")
        assert await _keyword_ids("src/memory_vault/services/search.py") == {target}

    @pytest.mark.asyncio
    async def test_url(self):
        target = await _add_chunk(
            "Reported at https://github.com/MihaiBuilds/memory-vault/issues/296 last week."
        )
        await _add_chunk("Unrelated note about the weather in Cluj.")
        url = "https://github.com/MihaiBuilds/memory-vault/issues/296"
        assert await _keyword_ids(url) == {target}

    @pytest.mark.asyncio
    async def test_email_address(self):
        target = await _add_chunk("Contact someone@example.com for access.")
        await _add_chunk("Unrelated note about the weather in Cluj.")
        assert await _keyword_ids("someone@example.com") == {target}

    @pytest.mark.asyncio
    async def test_version_number(self):
        target = await _add_chunk("Released as 1.7.0 in November.")
        await _add_chunk("Unrelated note about the weather in Cluj.")
        assert await _keyword_ids("1.7.0") == {target}

    @pytest.mark.asyncio
    async def test_plain_phrase(self):
        target = await _add_chunk("Notes on tuning vector search in PostgreSQL.")
        await _add_chunk("Unrelated note about the weather in Cluj.")
        assert await _keyword_ids("vector search") == {target}


class TestQueryBehaviour:
    @pytest.mark.asyncio
    async def test_all_words_come_first(self):
        target = await _add_chunk("Notes on tuning vector search in PostgreSQL.")
        await _add_chunk("Only vector is mentioned here.")
        assert await _keyword_ids("vector search") == {target}

    @pytest.mark.asyncio
    async def test_a_word_no_memory_has_does_not_empty_the_keyword_arm(self):
        # No memory holds "banana", so the all-words search finds nothing and
        # the search is repeated on the words that do occur.
        target = await _add_chunk("Notes on tuning vector search in PostgreSQL.")
        assert await _keyword_ids("vector banana") == {target}
        assert await _keyword_ids("banana") == set()

    @pytest.mark.asyncio
    async def test_stop_words_outside_postgres_list_do_not_block_a_match(self):
        # "use" is in the app's stop list but not in Postgres's English list.
        target = await _add_chunk("Notes on tuning vector search in PostgreSQL.")
        assert await _keyword_ids("how do I use vector search") == {target}

    @pytest.mark.asyncio
    async def test_numbers_are_kept(self):
        target = await _add_chunk("The vector column has 384 dimensions.")
        await _add_chunk("The vector column is nullable.")
        assert await _keyword_ids("vector 384 dimensions") == {target}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("query", ["", "   ", "???", "!@#$%", "what is the"])
    async def test_empty_and_junk_queries_add_no_rows(self, query):
        await _add_chunk("Notes on tuning vector search in PostgreSQL.")
        assert await _keyword_ids(query) == set()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("query", ["", "   ", "???", "!@#$%", "what is the"])
    async def test_hybrid_search_survives_empty_and_junk_queries(self, query, caplog):
        stored = await _add_chunk(
            "Notes on tuning vector search in PostgreSQL.", with_embedding=True
        )
        with caplog.at_level("WARNING"):
            results, _variations, _ms = await hybrid_search(query)
        assert not [r for r in caplog.records if r.levelname in ("ERROR", "CRITICAL")]
        # The vector arm still answers; the keyword arm adds nothing of its own.
        assert [str(r.chunk_id) for r in results] == [stored]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        [
            "a & b",
            "a | b",
            "!a",
            "vec:*",
            "(a",
            "a)",
            "it's",
            "foo' & bar",
            "a & | ! ( ) ' :*",
            "vector\\search",
            "vector\x00search",
        ],
    )
    async def test_query_operators_raise_no_exception(self, query):
        await _add_chunk("Notes on tuning vector search in PostgreSQL.")
        await _keyword_ids(query)

    @pytest.mark.asyncio
    async def test_nul_byte_acts_as_a_word_break(self):
        target = await _add_chunk("Notes on tuning vector search in PostgreSQL.")
        assert await _keyword_ids("vector\x00search") == {target}

    @pytest.mark.asyncio
    async def test_hybrid_search_survives_a_nul_byte(self):
        stored = await _add_chunk(
            "Notes on tuning vector search in PostgreSQL.", with_embedding=True
        )
        results, _variations, _ms = await hybrid_search("vector\x00search")
        assert [str(r.chunk_id) for r in results] == [stored]

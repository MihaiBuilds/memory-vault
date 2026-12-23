"""
Search finds exact words, and filters do not empty the results.

Three behaviours, each pinned with rows whose embeddings are chosen by the test
so the outcome does not depend on how the model happens to rank them:

* an exact code is found even when the meaning search ranks its memory last;
* a question that holds the code (or a plain number) still reaches the keyword
  arm, although some of its other words appear in no memory;
* the vector arm still fills the page when the nearest memories are forgotten,
  or when the limit asks for more than HNSW's default breadth.
"""

from __future__ import annotations

import contextlib
import uuid

import numpy as np
import psycopg
import pytest

from memory_vault.models.db import execute_query, fetch_all, fetch_one, get_pool
from memory_vault.services import search as search_mod
from memory_vault.services.embedding import embed
from memory_vault.services.search import (
    _build_where_clause,
    _keyword_search,
    hybrid_search,
)

DIM = 384


async def _space_id() -> int:
    row = await fetch_one("SELECT id FROM memory_spaces ORDER BY id LIMIT 1")
    return row["id"]


def _unit(vec) -> list[float]:
    arr = np.asarray(vec, dtype=float)
    return (arr / np.linalg.norm(arr)).tolist()


def _near(base: list[float], rng: np.random.Generator, noise: float = 0.02) -> list[float]:
    return _unit(np.asarray(base) + noise * rng.standard_normal(DIM))


async def _insert(rows: list[tuple[str, list[float], bool]]) -> list[str]:
    """Insert (content, embedding, forgotten) rows; return their ids in order."""
    space = await _space_id()
    pool = await get_pool()
    ids = [str(uuid.uuid4()) for _ in rows]
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany(
            "INSERT INTO chunks (id, space_id, content, embedding, chunk_index, metadata) "
            "VALUES (%s, %s, %s, %s::vector, %s, %s::jsonb)",
            [
                (cid, space, content, str(vec), i, '{"forgotten": true}' if forgotten else "{}")
                for i, (cid, (content, vec, forgotten)) in enumerate(zip(ids, rows, strict=True))
            ],
        )
    await execute_query("ANALYZE chunks", commit=True)
    return ids


def _far_vector(base: list[float]) -> list[float]:
    """A vector pointing away from `base`, so the meaning search ranks it last."""
    return _unit(-np.asarray(base))


async def _crowd_and_target(query_for_vectors: str, target_text: str, crowd_text) -> str:
    """120 memories close in meaning to the query, plus one far away that holds the code."""
    rng = np.random.default_rng(7)
    base = embed(query_for_vectors)
    rows = [(crowd_text(i), _near(base, rng), False) for i in range(120)]
    rows.append((target_text, _far_vector(base), False))
    ids = await _insert(rows)
    return ids[-1]


class TestExactCodeIsNotLostToMeaning:
    async def test_bare_code_is_found_when_meaning_ranks_its_memory_last(self):
        target = await _crowd_and_target(
            "INV-10432",
            "Garden club minutes. The balance for INV-10432 was settled in March.",
            lambda i: f"Routine reminder note {i} about the quarterly review.",
        )
        results, _, _ = await hybrid_search("INV-10432", limit=10)
        assert target in [r.chunk_id for r in results]

    async def test_reserved_places_are_at_most_three(self):
        rng = np.random.default_rng(3)
        base = embed("settlement ledger")
        far = _far_vector(base)
        rows = [(f"Routine reminder note {i}.", _near(base, rng), False) for i in range(60)]
        rows += [(f"settlement ledger entry {i} unrelated filler", far, False) for i in range(6)]
        ids = await _insert(rows)
        results, _, _ = await hybrid_search("settlement ledger", limit=10)
        found = {r.chunk_id for r in results}
        assert len(found & set(ids[-6:])) == 3

    async def test_short_limit_never_hands_more_than_half_the_places_to_exact_hits(self):
        rng = np.random.default_rng(5)
        base = embed("settlement ledger")
        far = _far_vector(base)
        rows = [(f"Routine reminder note {i}.", _near(base, rng), False) for i in range(60)]
        rows += [(f"settlement ledger entry {i} unrelated filler", far, False) for i in range(6)]
        ids = await _insert(rows)
        results, _, _ = await hybrid_search("settlement ledger", limit=2)
        assert len({r.chunk_id for r in results} & set(ids[-6:])) == 1


@pytest.mark.parametrize(
    ("question", "code", "other_words"),
    [
        ("what happened with invoice INV-10432?", "INV-10432", "invoice reminder"),
        ("who paid 48213?", "48213", "invoice reminder"),
        ("what is KX-7?", "KX-7", "equipment reminder"),
        ("who paid invoice INV-10432 for the customer?", "INV-10432", "invoice paid customer"),
    ],
)
class TestQuestionWithACode:
    async def _setup(self, question: str, code: str, other_words: str) -> str:
        # The target holds the code but none of the question's other words.
        return await _crowd_and_target(
            question,
            f"Settled {code} yesterday after the audit.",
            lambda i: f"{other_words} note {i} {other_words} for the customer who paid",
        )

    async def test_keyword_arm_finds_the_memory(self, question, code, other_words):
        target = await self._setup(question, code, other_words)
        where, params = _build_where_clause(None, None)
        rows = await _keyword_search(question, where, params, 30)
        assert target in {str(r["chunk_id"]) for r in rows}

    async def test_memory_reaches_the_top_ten(self, question, code, other_words):
        target = await self._setup(question, code, other_words)
        results, _, _ = await hybrid_search(question, limit=10)
        assert target in [r.chunk_id for r in results]


LONG_QUESTIONS = [
    ("plain number", "48213"),
    ("code with a dash", "INV-10432"),
    ("short code", "KX-7"),
]


def _long_question(code: str) -> str:
    return (
        "Can you check our notes and find out whether the supplier in Hamburg "
        f"already paid the late delivery fee for invoice {code}?"
    )


@pytest.mark.parametrize(("_name", "code"), LONG_QUESTIONS)
class TestCodeAtTheEndOfALongQuestion:
    async def test_the_question_is_long(self, _name, code):
        assert len(_long_question(code).split()) >= 20

    async def test_the_code_is_in_the_word_list(self, _name, code):
        words = search_mod._fallback_terms(_long_question(code))
        assert any(w.strip("?") == code for w in words)
        assert len(words) <= 8

    async def _setup(self, code: str) -> str:
        # The target holds the code and none of the other words; 120 memories
        # share the other words.
        question = _long_question(code)
        return await _crowd_and_target(
            question,
            f"Settled {code} yesterday after the audit.",
            lambda i: f"note {i}: supplier paid late delivery fee, check invoice notes",
        )

    async def test_keyword_part_finds_the_memory(self, _name, code):
        target = await self._setup(code)
        where, params = _build_where_clause(None, None)
        rows = await _keyword_search(_long_question(code), where, params, 30)
        assert target in {str(r["chunk_id"]) for r in rows}

    async def test_memory_reaches_the_top_ten(self, _name, code):
        target = await self._setup(code)
        results, _, _ = await hybrid_search(_long_question(code), limit=10)
        assert target in [r.chunk_id for r in results]


class TestWordListChoice:
    async def test_a_huge_query_is_cut_in_well_under_a_second(self):
        import time

        query = " ".join(f"code{i}" for i in range(100_000))
        started = time.perf_counter()
        words = search_mod._fallback_terms(query)
        elapsed = time.perf_counter() - started
        assert words == [f"code{i}" for i in range(8)]
        assert elapsed < 2.0, f"cutting 100,000 words took {elapsed:.1f} s"

    async def test_without_digits_the_first_eight_words_stay(self):
        query = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda"
        assert search_mod._fallback_terms(query) == query.split()[:8]

    async def test_words_with_a_digit_come_first_and_the_rest_fill_up(self):
        query = "one two three four five six seven eight nine ten INV-10432"
        words = search_mod._fallback_terms(query)
        assert words == ["one", "two", "three", "four", "five", "six", "seven", "INV-10432"]

    async def test_at_most_eight_words_even_when_more_contain_a_digit(self):
        query = "a1 b2 c3 d4 e5 f6 g7 h8 i9 j10 plain words"
        words = search_mod._fallback_terms(query)
        assert words == ["a1", "b2", "c3", "d4", "e5", "f6", "g7", "h8"]


class TestReservedPlacesInTheAnyWordSearch:
    async def _crowd(self, question: str, extra: list[tuple[str, bool]], crowd_words: str):
        """120 memories near the question by meaning, plus `extra` ones far from it."""
        rng = np.random.default_rng(7)
        base = embed(question)
        rows = [(f"note {i}: {crowd_words}", _near(base, rng), False) for i in range(120)]
        far = _far_vector(base)
        rows += [(text, far if is_far else _near(base, rng), False) for text, is_far in extra]
        return await _insert(rows)

    async def test_code_is_found_when_another_word_of_the_question_is_in_two_other_memories(self):
        question = _long_question("INV-10432")
        ids = await self._crowd(
            question,
            [
                ("Settled INV-10432 yesterday after the audit.", True),
                ("Hamburg office moved to a new street.", False),
                ("Hamburg trip report for the spring.", False),
            ],
            "supplier paid late delivery fee, check invoice notes",
        )
        results, _, _ = await hybrid_search(question, limit=10)
        assert ids[120] in [r.chunk_id for r in results]

    async def test_two_codes_in_one_question_each_find_their_own_memory(self):
        question = "compare invoice INV-10432 with INV-20871"
        ids = await self._crowd(
            question,
            [
                ("Settled INV-10432 yesterday after the audit.", True),
                ("Refunded INV-20871 last week after the audit.", True),
            ],
            "compare invoice notes and reminders",
        )
        results, _, _ = await hybrid_search(question, limit=10)
        found = [r.chunk_id for r in results]
        assert ids[120] in found
        assert ids[121] in found

    async def test_a_common_number_gives_no_reserved_places(self):
        question = "what is the 2026 forecast"
        ids = await self._crowd(
            question,
            [(f"Budget 2026 line {i} is approved.", True) for i in range(30)],
            "budget note about the plan",
        )
        results, _, _ = await hybrid_search(question, limit=10)
        assert not set(ids[120:]) & {r.chunk_id for r in results}

    async def test_without_digits_a_hit_needs_every_distinctive_word(self):
        question = "alpha beta"
        ids = await self._crowd(
            question,
            [("alpha only here, nothing more.", True), ("beta only here, nothing more.", True)],
            "unrelated filler text",
        )
        results, _, _ = await hybrid_search(question, limit=10)
        assert not set(ids[120:]) & {r.chunk_id for r in results}


class TestKeyTermsAreSafeAndKeepNumbers:
    async def test_numbers_and_codes_survive_term_extraction(self):
        assert search_mod._fallback_terms("invoice INV-10432") == ["invoice", "INV-10432"]
        assert search_mod._fallback_terms("who paid 48213?") == ["paid", "48213?"]
        assert search_mod._fallback_terms("what is KX-7?") == ["KX-7?"]

    async def test_query_syntax_characters_are_data(self):
        await _insert([("Notes on tuning vector search.", embed("vector search"), False)])
        where, params = _build_where_clause(None, None)
        for query in ("nothing & | ! ( ) :* happened", "foo' ; DROP TABLE chunks --", "a:*b <-> c"):
            await _keyword_search(query, where, params, 30)
        row = await fetch_one("SELECT to_regclass('public.chunks') AS t")
        assert row["t"] is not None

    async def test_all_words_still_win_when_they_match(self):
        both = await _insert(
            [
                ("Notes on tuning vector search in PostgreSQL.", embed("vector search"), False),
                ("Only vector is mentioned here.", embed("vector"), False),
            ]
        )
        where, params = _build_where_clause(None, None)
        rows = await _keyword_search("vector search", where, params, 30)
        assert {str(r["chunk_id"]) for r in rows} == {both[0]}


async def _set_connection_default(setting: str, value: str | None) -> None:
    """Set (or, with None, reset) a setting's default on every idle pooled connection."""
    pool = await get_pool()
    async with contextlib.AsyncExitStack() as stack:
        # Hold them all at once, so each is a different connection. Only idle
        # connections can be borrowed without waiting: `pool_size` also counts
        # one that another test left still opening, which would wait 30 s.
        conns = [
            await stack.enter_async_context(pool.connection())
            for _ in range(pool.get_stats()["pool_available"])
        ]
        for conn in conns:
            await conn.execute(f"RESET {setting}" if value is None else f"SET {setting} = {value}")
        if value is not None:
            # Each held connection is a different one: all must now have it.
            for conn in conns:
                cur = await conn.execute(f"SHOW {setting}")
                assert (await cur.fetchone())[setting] == value
    if value is not None:
        seen = {(await fetch_all(f"SHOW {setting}"))[0][setting] for _ in range(20)}
        assert seen == {value}, f"pooled connections do not all start with {value}: {seen}"


@pytest.fixture
async def server_default_without_iterative_scan():
    """Connections start the way a server on pgvector 0.8 does: iterative scan off.

    Newer pgvector turns it on by default, which would hide the problem. The
    search must not depend on the server's default.
    """
    await _set_connection_default("hnsw.iterative_scan", "off")
    yield
    await _set_connection_default("hnsw.iterative_scan", None)


@pytest.mark.usefixtures("server_default_without_iterative_scan")
class TestVectorArmFillsThePage:
    async def _big_space(self, forget_near: int = 0) -> list[str]:
        rng = np.random.default_rng(11)
        base = embed("zebra migration patterns")
        rows = [
            (f"zebra migration patterns note {i}", _near(base, rng, 0.05), True)
            for i in range(forget_near)
        ]
        rows += [(f"filler {i}", _unit(rng.standard_normal(DIM)), False) for i in range(6000)]
        return await _insert(rows)

    async def test_forgotten_nearest_memories_do_not_empty_the_results(self):
        await self._big_space(forget_near=200)
        results, _, _ = await hybrid_search("zebra migration patterns", limit=10, enrich=False)
        assert len(results) == 10
        assert all("zebra" not in r.content for r in results)

    async def test_limit_fifty_is_filled(self):
        await self._big_space()
        results, _, _ = await hybrid_search("zebra migration patterns", limit=50, enrich=False)
        assert len(results) == 50


class _Recorder:
    """Reads the index settings in force when the vector query runs, then lets it run.

    The settings are read on the same connection, just before the query, so this
    sees what the query sees, not what the code asked for.
    """

    def __init__(self, monkeypatch, fail_on: str | None = None, error=psycopg.errors.InvalidName):
        self.runs: list[dict[str, str]] = []
        original = psycopg.AsyncConnection.execute
        recorder = self

        async def execute(conn, query, params=None, **kwargs):
            if isinstance(query, str) and params and params[0] == fail_on:
                raise error(f'invalid configuration parameter "{fail_on}"')
            if isinstance(query, str) and "<=>" in query and "ts_rank" not in query:
                seen = {}
                for name in ("hnsw.ef_search", "hnsw.iterative_scan"):
                    cur = await original(conn, f"SHOW {name}")
                    seen[name] = (await cur.fetchone())[name]
                recorder.runs.append(seen)
            return await original(conn, query, params, **kwargs)

        monkeypatch.setattr(psycopg.AsyncConnection, "execute", execute)

    def used(self, name: str) -> list[str]:
        return [run[name] for run in self.runs]


@pytest.mark.usefixtures("server_default_without_iterative_scan")
class TestVectorSettings:
    async def _some(self):
        await _insert([("Hybrid search combines vectors and words.", embed("hybrid"), False)])

    async def test_without_a_caller_value_breadth_covers_three_times_the_limit(self, monkeypatch):
        await self._some()
        rec = _Recorder(monkeypatch)
        await hybrid_search("hybrid search", limit=50, enrich=False)
        assert rec.used("hnsw.ef_search") == ["150"]

    async def test_breadth_stays_at_the_default_for_a_short_page(self, monkeypatch):
        await self._some()
        rec = _Recorder(monkeypatch)
        await hybrid_search("hybrid search", limit=5, enrich=False)
        assert rec.used("hnsw.ef_search") == ["40"]

    async def test_breadth_is_never_lowered_below_what_the_server_uses(self, monkeypatch):
        await self._some()
        await _set_connection_default("hnsw.ef_search", "200")
        try:
            rec = _Recorder(monkeypatch)
            await hybrid_search("hybrid search", limit=5, enrich=False)
            assert rec.used("hnsw.ef_search") == ["200"]
        finally:
            await _set_connection_default("hnsw.ef_search", None)

    @pytest.mark.parametrize(
        ("given", "used"), [(7, "7"), (40, "40"), (100, "100"), (99999, "1000")]
    )
    async def test_callers_value_is_kept_exactly(self, monkeypatch, given, used):
        await self._some()
        rec = _Recorder(monkeypatch)
        await hybrid_search("hybrid search", limit=50, enrich=False, ef_search=given)
        assert rec.used("hnsw.ef_search") == [used]

    async def test_iterative_scan_is_switched_on(self, monkeypatch):
        await self._some()
        rec = _Recorder(monkeypatch)
        await hybrid_search("hybrid search", limit=10, enrich=False)
        assert rec.used("hnsw.iterative_scan") == ["strict_order"]

    async def test_setting_does_not_leak_to_the_next_query(self):
        await self._some()
        await hybrid_search("hybrid search", limit=50, enrich=False)
        seen = {(await fetch_all("SHOW hnsw.ef_search"))[0]["hnsw.ef_search"] for _ in range(8)}
        assert seen == {"40"}

    async def test_search_works_where_iterative_scan_is_not_supported(self, monkeypatch):
        await self._some()
        rec = _Recorder(monkeypatch, fail_on="hnsw.iterative_scan")
        results, _, _ = await hybrid_search("hybrid search", limit=10, enrich=False)
        assert len(results) == 1
        assert rec.used("hnsw.iterative_scan") == ["off"]
        assert rec.used("hnsw.ef_search") == ["40"]

    @pytest.mark.parametrize(
        "error",
        [
            psycopg.errors.UndefinedObject,
            psycopg.errors.InvalidName,
            psycopg.errors.InvalidParameterValue,
        ],
    )
    async def test_every_error_a_server_gives_for_an_unknown_setting_is_tolerated(
        self, monkeypatch, error
    ):
        await self._some()
        _Recorder(monkeypatch, fail_on="hnsw.iterative_scan", error=error)
        results, _, _ = await hybrid_search("hybrid search", limit=10, enrich=False)
        assert len(results) == 1

    @pytest.mark.parametrize(
        "error",
        [psycopg.errors.QueryCanceled, psycopg.OperationalError, psycopg.errors.AdminShutdown],
    )
    async def test_other_errors_are_not_hidden_as_a_missing_setting(self, monkeypatch, error):
        await self._some()
        _Recorder(monkeypatch, fail_on="hnsw.iterative_scan", error=error)
        with pytest.raises(psycopg.Error):
            await hybrid_search("hybrid search", limit=10, enrich=False)

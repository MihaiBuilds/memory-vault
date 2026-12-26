"""
Hybrid search engine — vector similarity + full-text keyword matching + RRF merging.

expand_query():   generates query variations using tokenizer-based keyword extraction.
hybrid_search():  combines vector (HNSW) + full-text (tsvector GIN), merges via RRF.
log_query():      writes to query_log for observability.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import string
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import psycopg

from memory_vault.config import settings
from memory_vault.models.db import (
    execute_query,
    fetch_all,
    fetch_one,
    get_pool,
)
from memory_vault.services.embedding import _get_model, embed, embed_batch

logger = logging.getLogger(__name__)


def parse_since(value: str) -> datetime:
    """Parse an ISO-8601 timestamp for the `since` search filter.

    Aware inputs (e.g. `2026-01-01T00:00:00-05:00`, `2026-01-01T00:00:00Z`)
    are converted to UTC — the caller's offset is respected. Naive inputs
    (e.g. `2026-01-01`, `2026-01-01T00:00:00`) are assumed UTC per the
    documented API contract and tagged accordingly.

    Raises ValueError on invalid ISO strings — callers wrap it in their
    preferred error shape (HTTPException for REST, JSON error for MCP).
    """
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    try:
        return parsed.astimezone(UTC)
    except OverflowError as e:
        # The first or last day of the calendar, moved past it by its offset.
        raise ValueError("The date is outside the possible dates") from e


_STOP_WORDS = {
    "what",
    "how",
    "why",
    "when",
    "where",
    "who",
    "which",
    "whom",
    "whose",
    "does",
    "do",
    "did",
    "is",
    "are",
    "was",
    "were",
    "be",
    "been",
    "being",
    "have",
    "has",
    "had",
    "can",
    "could",
    "should",
    "would",
    "will",
    "shall",
    "may",
    "might",
    "must",
    "the",
    "a",
    "an",
    "and",
    "or",
    "but",
    "not",
    "in",
    "on",
    "at",
    "to",
    "for",
    "of",
    "with",
    "by",
    "from",
    "as",
    "if",
    "then",
    "than",
    "that",
    "this",
    "it",
    "its",
    "my",
    "your",
    "his",
    "her",
    "our",
    "their",
    "i",
    "you",
    "he",
    "she",
    "we",
    "they",
    "me",
    "him",
    "us",
    "them",
    "about",
    "into",
    "through",
    "during",
    "before",
    "after",
    "up",
    "down",
    "out",
    "off",
    "over",
    "under",
    "again",
    "there",
    "here",
    "some",
    "any",
    "all",
    "each",
    "every",
    "no",
    "nor",
    "so",
    "very",
    "just",
    "also",
    "like",
    "use",
    "using",
    "used",
    "get",
    "set",
    "make",
    "take",
    "give",
    "tell",
    "say",
}

_RRF_K = settings.rrf_k
_FTS_WEIGHT = 0.5
_IMPORTANCE_WEIGHT = 0.15
_RECENCY_HALF_LIFE_DAYS = 90
_RECENCY_MAX_BOOST = 0.05

# HNSW search breadth. Higher values search more of the index, trading latency
# for recall; the server default is 40. The ceiling is not pgvector's limit
# (1000) but a practical one: this is a knob a caller can set per request, and
# a large value turns one search into a slow scan. Capping it keeps a careless
# or hostile caller from doing that to an instance.
_EF_SEARCH_MIN = 1
_EF_SEARCH_MAX = 1000

# pgvector's own default breadth, used when the server reports none.
_EF_SEARCH_DEFAULT = 40

# With a filter on top of an approximate index scan (forgotten memories, space,
# date), the scan has to go on until enough rows pass the filter. pgvector
# 0.8 added this; older versions do not have the setting. `strict_order` keeps
# results in exact distance order, as before.
_ITERATIVE_SCAN_SETTING = "hnsw.iterative_scan"
_ITERATIVE_SCAN_MODE = "strict_order"
# What a server answers for a setting it does not know or does not accept.
# Anything else (a lost connection, a cancelled statement) is a real failure.
_UNKNOWN_SETTING_ERRORS = (
    psycopg.errors.UndefinedObject,
    psycopg.errors.InvalidName,
    psycopg.errors.InvalidParameterValue,
)

# Keyword hits that are guaranteed a place in the results, however the meaning
# search ranks their memories. At most half of the places (rounded up), so a
# short page is never taken over.
_KEYWORD_RESERVED_PLACES = 3

# When no memory holds every word, the search is repeated on any of the words.
# A word found in at most this many memories is a distinctive one (a code, a
# name); a word found in more is common and only breaks ties. Counting stops
# at the cap, so a common word costs no more than a rare one.
_FALLBACK_MAX_WORDS = 8
_RARE_WORD_MAX_MEMORIES = 25
_WORD_COUNT_CAP = 100
_COMMON_WORD_WEIGHT = 0.001


@dataclass
class SearchResult:
    chunk_id: str
    content: str
    similarity: float
    speaker: str | None
    space: str
    source: str | None
    created_at: datetime | None
    metadata: dict = field(default_factory=dict)


def expand_query(query_text: str) -> list[str]:
    """
    Generate up to 3 query variations:
      [0] Original query
      [1] Keyword-focused (extracted key terms)
      [2] Broader contextual (question -> statement)
    """
    variations = [query_text]

    keywords = _extract_key_terms(query_text)

    if keywords:
        variations.append(" ".join(keywords))

    broad = _make_broad_variation(query_text, keywords)
    if broad and broad != query_text and broad != variations[-1]:
        variations.append(broad)

    if len(variations) < 2:
        cleaned = re.sub(r"[?!.,;:]", "", query_text).strip()
        if cleaned != query_text:
            variations.append(cleaned)

    return variations[:3]


def _extract_key_terms(text: str) -> list[str]:
    """Use the tokenizer to find content-bearing words via WordPiece subword analysis."""
    model = _get_model()
    tokenizer = model.tokenizer

    tokens = tokenizer.tokenize(text)

    words: list[tuple[str, int]] = []
    current_word_parts: list[str] = []

    for tok in tokens:
        if tok.startswith("##"):
            current_word_parts.append(tok[2:])
        else:
            if current_word_parts:
                word = "".join(current_word_parts)
                words.append((word, len(current_word_parts)))
            current_word_parts = [tok]

    if current_word_parts:
        word = "".join(current_word_parts)
        words.append((word, len(current_word_parts)))

    key_terms = []
    seen: set[str] = set()
    for word, _subword_count in sorted(words, key=lambda w: w[1], reverse=True):
        lower = word.lower()
        if lower not in _STOP_WORDS and lower not in seen and len(word) >= 3 and not word.isdigit():
            original = _find_original_case(text, word)
            key_terms.append(original)
            seen.add(lower)

    return key_terms


def _find_original_case(text: str, word: str) -> str:
    pattern = re.compile(re.escape(word), re.IGNORECASE)
    match = pattern.search(text)
    return match.group(0) if match else word


def _make_broad_variation(query: str, keywords: list[str]) -> str:
    q = query.strip().rstrip("?")
    q_lower = q.lower()

    for prefix in (
        "what ",
        "how ",
        "why ",
        "when ",
        "where ",
        "who ",
        "which ",
        "does ",
        "do ",
        "is ",
        "are ",
        "can ",
        "could ",
        "should ",
        "tell me about ",
    ):
        if q_lower.startswith(prefix):
            q = q[len(prefix) :]
            break

    if len(keywords) >= 2:
        return f"{q} — {' '.join(keywords[:4])}"

    return q


def _build_where_clause(
    space_ids: list[int] | None,
    since: datetime | None,
) -> tuple[list[str], list[Any]]:
    """Build shared WHERE clauses for both search arms.

    space_ids semantics:
      None → no space filter (search every space)
      []   → caller asked for specific spaces but none resolved; return zero rows
             (a hard `false` predicate) rather than silently widening to every space
      [ids...] → filter to those space IDs
    """
    where_clauses: list[str] = ["(c.metadata->>'forgotten')::boolean IS NOT TRUE"]
    params: list[Any] = []

    if space_ids is not None:
        if space_ids:
            placeholders = ", ".join(["%s"] * len(space_ids))
            where_clauses.append(f"c.space_id IN ({placeholders})")
            params.extend(space_ids)
        else:
            where_clauses.append("false")

    if since:
        where_clauses.append("c.created_at >= %s")
        params.append(since)

    return where_clauses, params


async def _fetch_vector_rows(
    sql: str, params: tuple, vec_limit: int, ef_search: int | None
) -> list[dict]:
    """Run the vector query with its index settings applied on the same connection.

    `set_config(..., true)` scopes each value to this transaction, so nothing
    leaks into the next query that borrows the connection. Values are bound
    parameters, never part of the SQL text.

    Without a caller value, `ef_search` is raised to the number of rows asked
    for, never lowered below what the server already uses. Iterative scan is
    switched on in its own savepoint: a server whose pgvector does not know the
    setting refuses it, and the search then goes on without it.
    """
    pool = await get_pool()
    async with pool.connection() as conn:
        if ef_search is not None:
            # The caller's value is kept as given, clamped to the allowed range.
            clamped = max(_EF_SEARCH_MIN, min(int(ef_search), _EF_SEARCH_MAX))
            await conn.execute("SELECT set_config('hnsw.ef_search', %s, true)", (str(clamped),))
        else:
            wanted = min(max(vec_limit, _EF_SEARCH_MIN), _EF_SEARCH_MAX)
            await conn.execute(
                "SELECT set_config('hnsw.ef_search', greatest("
                "coalesce(nullif(current_setting('hnsw.ef_search', true), '')::int, %s::int), "
                "%s::int)::text, true)",
                (_EF_SEARCH_DEFAULT, wanted),
            )
        try:
            async with conn.transaction():
                await conn.execute(
                    "SELECT set_config(%s, %s, true)",
                    (_ITERATIVE_SCAN_SETTING, _ITERATIVE_SCAN_MODE),
                )
        except _UNKNOWN_SETTING_ERRORS:
            logger.info("pgvector has no %s; searching without it", _ITERATIVE_SCAN_SETTING)
        cur = await conn.execute(sql, params)
        return await cur.fetchall()  # type: ignore[return-value]


def _reserve_keyword_places(
    scored: list[tuple[float, str, dict]], fts_rows: list[dict], limit: int
) -> list[tuple[float, str, dict]]:
    """Make sure the best exact keyword hits are among the first `limit` results.

    Merging by rank leaves a keyword-only hit below any memory the meaning search
    ranks in its top 60 or so, so a memory holding the exact code can be cut off.
    The top keyword hits that match every distinctive word of the query get up to
    `_KEYWORD_RESERVED_PLACES` places (at most half of the page). They take the
    places of the lowest-scoring other results; everything else keeps its order.
    """
    places = min(_KEYWORD_RESERVED_PLACES, (limit + 1) // 2)
    wanted = [str(r["chunk_id"]) for r in fts_rows if r.get("reserve")][:places]
    top = scored[:limit]
    shown = {cid for _, cid, _ in top}
    missing = [cid for cid in wanted if cid not in shown]
    if not missing:
        return scored
    by_id = {item[1]: item for item in scored}
    protected = set(wanted)
    kept = [item for item in top if item[1] in protected] + [by_id[cid] for cid in missing]
    others = [item for item in top if item[1] not in protected][: limit - len(kept)]
    return sorted(kept + others, key=lambda x: x[0], reverse=True)


async def hybrid_search(
    query_text: str,
    space_ids: list[int] | None = None,
    since: datetime | None = None,
    limit: int | None = None,
    *,
    enrich: bool = True,
    ef_search: int | None = None,
) -> tuple[list[SearchResult], list[str], int]:
    """
    Hybrid search: vector (HNSW) + full-text (tsvector GIN) + RRF merging.

    `ef_search` sets HNSW's search breadth for this query only, trading
    latency for recall on a corpus where the default misses relevant matches.
    A caller's value is used as given; out-of-range values are clamped rather
    than rejected, since this is a tuning hint and not a correctness input.
    None raises the breadth to `limit * 3`, the number of rows the vector part
    asks for, and never below what the server already uses.

    Returns: (results, query_variations, elapsed_ms)
    """
    if limit is None:
        limit = settings.search_default_limit

    # Before both arms: the vector arm's tokenizer fails on a lone surrogate
    # and the keyword arm's bind cannot encode one.
    query_text = clean_query_text(query_text)

    start = time.perf_counter()

    # Generate variations and embed
    variations = expand_query(query_text) if enrich else [query_text]
    if len(variations) > 1:
        vectors = await asyncio.to_thread(embed_batch, variations)
    else:
        vectors = [await asyncio.to_thread(embed, variations[0])]

    base_where, base_params = _build_where_clause(space_ids, since)

    # --- Arm 1: Vector search (multi-variation UNION ALL) ---

    vec_limit = limit * 3
    union_parts: list[str] = []
    vec_params: list[Any] = []

    for i, vec in enumerate(vectors):
        vec_str = str(vec)
        part_params: list[Any] = [vec_str]
        part_params.extend(base_params)
        part_params.extend([vec_str, vec_limit])

        where_sql = " AND ".join(base_where) if base_where else "TRUE"

        # nosec B608 — `where_sql` is composed from a closed list of literal
        # templates and IN-placeholders generated by `_build_where_clause`;
        # `i` is a controlled loop integer. User values bound via %s.
        union_parts.append(f"""(
            SELECT c.id AS chunk_id, c.content, c.speaker,
                   c.source, c.created_at,
                   ms.name AS space,
                   c.metadata, c.importance,
                   1 - (c.embedding <=> %s::vector) AS similarity,
                   {i} AS variation_idx
            FROM chunks c
            JOIN memory_spaces ms ON ms.id = c.space_id
            WHERE {where_sql}
            ORDER BY c.embedding <=> %s::vector
            LIMIT %s
        )""")  # nosec B608
        vec_params.extend(part_params)

    # nosec B608 — `union_parts` are produced above from closed-set literal
    # templates; `vec_sql` wraps that result without injecting any new
    # user-controlled fragment.
    vec_sql = f"""
        SELECT DISTINCT ON (chunk_id)
               chunk_id, content, speaker, source,
               created_at, space, similarity, metadata, importance
        FROM (
            {" UNION ALL ".join(union_parts)}
        ) AS merged
        ORDER BY chunk_id, similarity DESC
    """  # nosec B608
    vec_sql = f"""
        SELECT *, ROW_NUMBER() OVER (ORDER BY similarity DESC) AS rank
        FROM ({vec_sql}) AS deduped
    """  # nosec B608

    vec_rows = await _fetch_vector_rows(vec_sql, tuple(vec_params), vec_limit, ef_search)

    # --- Arm 2: Full-text search ---

    fts_rows = await _keyword_search(query_text, base_where, base_params, vec_limit)

    # --- Merge via Reciprocal Rank Fusion ---

    candidates: dict[str, dict] = {}

    for row in vec_rows:
        cid = str(row["chunk_id"])
        candidates[cid] = {"row": row, "vec_rank": row["rank"], "fts_rank": None}

    for row in fts_rows:
        cid = str(row["chunk_id"])
        if cid in candidates:
            candidates[cid]["fts_rank"] = row["rank"]
        else:
            candidates[cid] = {"row": row, "vec_rank": None, "fts_rank": row["rank"]}

    now_utc = datetime.now(UTC)
    scored: list[tuple[float, str, dict]] = []

    for cid, info in candidates.items():
        rrf = 0.0
        if info["vec_rank"] is not None:
            rrf += 1.0 / (_RRF_K + info["vec_rank"])
        if info["fts_rank"] is not None:
            rrf += _FTS_WEIGHT / (_RRF_K + info["fts_rank"])

        # Importance and recency modulate the retrieval score rather than
        # adding to it. Additive boosts (max +0.20) dwarfed the RRF rank
        # signal (rank 1 contributes ~0.016), so any recent high-importance
        # chunk outscored an exact match with default importance — burying
        # rank-1 results beyond the visible window. As multipliers (max
        # 1.2x) they break ties between similarly-relevant chunks but can
        # never invert a clear retrieval-rank difference.
        row = info["row"]
        importance = float(row.get("importance") or 0.5)
        boost = 1.0 + _IMPORTANCE_WEIGHT * importance

        created = row.get("created_at")
        if created:
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            age_days = max((now_utc - created).days, 0)
            recency_factor = 1.0 / (1.0 + age_days / _RECENCY_HALF_LIFE_DAYS)
            boost += _RECENCY_MAX_BOOST * recency_factor

        scored.append((rrf * boost, cid, info))

    scored.sort(key=lambda x: x[0], reverse=True)
    scored = _reserve_keyword_places(scored, fts_rows, limit)

    # --- Build results ---

    elapsed_ms = int((time.perf_counter() - start) * 1000)

    results = []
    for _rrf_score, cid, info in scored[:limit]:
        row = info["row"]

        meta = row.get("metadata") or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except (json.JSONDecodeError, TypeError):
                meta = {}

        if info["vec_rank"] is not None:
            sim = round(row.get("similarity", 0.0), 4)
        else:
            sim = round(0.3 + (0.1 / (info["fts_rank"] or 1)), 4)

        results.append(
            SearchResult(
                chunk_id=cid,
                content=row["content"],
                similarity=sim,
                speaker=row["speaker"],
                space=row["space"],
                source=row["source"],
                created_at=row["created_at"],
                metadata=meta,
            )
        )

    return results, variations, elapsed_ms


async def _keyword_search(
    query_text: str,
    base_where: list[str],
    base_params: list[Any],
    limit: int,
) -> list[dict]:
    """Keyword arm of hybrid search: full-text match over `chunks.content_tsv`.

    Memories that hold every word come first. When there are none, the search is
    repeated on any of the words (see `_any_word_search`), so a question with one
    word that no memory has still finds the memory with the code in it.

    Each row carries `reserve`: whether it may take one of the places kept for
    exact hits (see `_reserve_keyword_places`).
    """
    tsquery = _build_tsquery(query_text)
    if not tsquery:
        return []
    fts_where = list(base_where)
    fts_where.append("c.content_tsv @@ plainto_tsquery('english', %s)")
    fts_where_sql = " AND ".join(fts_where)

    fts_params: list[Any] = [tsquery, tsquery]
    fts_params.extend(base_params)
    fts_params.append(tsquery)
    fts_params.append(limit)

    # nosec B608 — `fts_where_sql` extends `_build_where_clause` output
    # with one literal template ("c.content_tsv @@ plainto_tsquery(...)") plus
    # %s placeholders. User values are bound via parameters.
    fts_sql = f"""
        SELECT c.id AS chunk_id, c.content, c.speaker,
               c.source, c.created_at,
               ms.name AS space,
               c.metadata, c.importance,
               ts_rank(c.content_tsv, plainto_tsquery('english', %s)) AS fts_rank,
               ROW_NUMBER() OVER (
                   ORDER BY ts_rank(c.content_tsv, plainto_tsquery('english', %s)) DESC
               ) AS rank
        FROM chunks c
        JOIN memory_spaces ms ON ms.id = c.space_id
        WHERE {fts_where_sql}
        ORDER BY rank
        LIMIT %s
    """  # nosec B608
    fts_rows = await fetch_all(fts_sql, tuple(fts_params))
    if fts_rows:
        for row in fts_rows:
            row["reserve"] = True
        return fts_rows
    return await _any_word_search(query_text, base_where, base_params, limit)


async def _any_word_search(
    query_text: str,
    base_where: list[str],
    base_params: list[Any],
    limit: int,
) -> list[dict]:
    """Second keyword search: memories that hold any of the query's words.

    Numbers and codes stay in (a plain number, `INV-10432`, `KX-7`), cut the same
    way as the index cuts them. Every word becomes its own `plainto_tsquery`
    parameter, so no query text is ever read as search syntax.

    Ranking has to let a rare word beat common ones: a code that is in one memory
    must not lose to the hundreds that share a word like "invoice". Each word is
    counted (up to a cap) in the memories the filters allow. Words found nowhere
    are dropped. Memories are ordered by how many distinctive words they hold,
    rarer first, then by the common words. A memory may take an exact-hit place
    when it holds every distinctive word, or, if the query has distinctive words
    with a digit, when it holds at least one of those.
    """
    words = _fallback_terms(query_text)
    if not words:
        return []
    where_sql = " AND ".join(base_where) if base_where else "TRUE"

    # nosec B608 — `where_sql` comes from `_build_where_clause`; words are bound.
    count_sql = f"""
        SELECT t.ord,
               (SELECT count(*) FROM (
                    SELECT 1 FROM chunks c
                    WHERE {where_sql}
                      AND c.content_tsv @@ plainto_tsquery('english', t.word)
                    LIMIT %s
                ) AS hits) AS memories
        FROM unnest(%s::text[]) WITH ORDINALITY AS t(word, ord)
    """  # nosec B608
    counts = await fetch_all(count_sql, (*base_params, _WORD_COUNT_CAP, words))
    found = {row["ord"] - 1: row["memories"] for row in counts if row["memories"] > 0}
    if not found:
        return []

    used = [(words[i], found[i]) for i in sorted(found)]
    rare = [(w, n) for w, n in used if n <= _RARE_WORD_MAX_MEMORIES]
    match = "(c.content_tsv @@ plainto_tsquery('english', %s))"
    rare_sql = " + ".join(f"{match}::int" for _ in rare) or "0"
    # Distinctive words with a digit are codes and numbers. When the query has
    # some, a hit that holds any one of them may take a reserved place; two codes
    # in one question are usually in two different memories.
    coded = [(w, n) for w, n in rare if any(ch.isdigit() for ch in w)]
    coded_sql = " + ".join(f"{match}::int" for _ in coded) or "0"
    score_sql = " + ".join(f"{match}::int * %s::float8" for _ in used)
    any_sql = " || ".join("plainto_tsquery('english', %s)" for _ in used)
    # With a distinctive word in the query, only memories that hold one are
    # candidates: those that hold nothing but common words would rank below
    # them anyway, and finding them costs a scan over most of the space.
    candidates = rare or used
    or_sql = " OR ".join(match for _ in candidates)

    params: list[Any] = [w for w, _ in rare]
    params.extend(w for w, _ in coded)
    for word, memories in used:
        params.extend(
            [
                word,
                1.0 + 1.0 / memories
                if memories <= _RARE_WORD_MAX_MEMORIES
                else _COMMON_WORD_WEIGHT,
            ]
        )
    params.extend(w for w, _ in used)
    params.extend(base_params)
    params.extend(w for w, _ in candidates)
    params.append(limit)

    # nosec B608 — every fragment is a closed literal template repeated once per
    # word; words and weights are bound parameters.
    sql = f"""
        SELECT c.id AS chunk_id, c.content, c.speaker,
               c.source, c.created_at,
               ms.name AS space,
               c.metadata, c.importance,
               ({rare_sql}) AS rare_matched,
               ({coded_sql}) AS coded_matched,
               ROW_NUMBER() OVER (
                   ORDER BY ({score_sql}) DESC, ts_rank(c.content_tsv, {any_sql}) DESC
               ) AS rank
        FROM chunks c
        JOIN memory_spaces ms ON ms.id = c.space_id
        WHERE {where_sql} AND ({or_sql})
        ORDER BY rank
        LIMIT %s
    """  # nosec B608
    rows = await fetch_all(sql, tuple(params))
    for row in rows:
        every_rare = row.pop("rare_matched") == len(rare)
        any_coded = row.pop("coded_matched") >= 1
        row["reserve"] = bool(rare) and (any_coded if coded else every_rare)
    return rows


def clean_query_text(text: str) -> str:
    """Return `text` with each lone surrogate (category Cs) replaced by a space.

    A lone surrogate is half of a pair with no other half. It is not valid text:
    the embedding tokenizer rejects it, and neither a database bind nor a
    print can encode it. It counts as a space, as control characters already
    do in the keyword arm. A valid pair written as one character (an emoji) is
    a single code point and is not touched. Applied once at the start of the
    search path, and again in `log_query`, which the callers feed directly.
    """
    return "".join(" " if unicodedata.category(ch) == "Cs" else ch for ch in text)


def _query_words(query_text: str) -> list[str]:
    """The words of a query worth searching for, in order.

    The query is split on whitespace only, so an email address, URL, file path
    or version number stays in one piece, the way the index stores it. Words in
    `_STOP_WORDS` are dropped (ignoring punctuation around them), and so are
    pieces with no letter or digit. Numbers and codes are kept.
    """
    # Control characters (including NUL, which Postgres rejects) and lone
    # surrogates, which cannot be encoded, count as spaces.
    cleaned = "".join(" " if unicodedata.category(ch) in ("Cc", "Cs") else ch for ch in query_text)
    terms = []
    for word in cleaned.split():
        core = word.strip(string.punctuation)
        if not any(ch.isalnum() for ch in core):
            continue
        if core.lower() in _STOP_WORDS:
            continue
        terms.append(word)
    return terms


def _build_tsquery(query_text: str) -> str | None:
    """Return the words to search for, or None when no usable word is left.

    The result is plain text for `plainto_tsquery`, which parses it with the
    same rules as the index and ANDs the terms. It is never passed to
    `to_tsquery`, so characters such as `&`, `|`, `!` and `:*` cannot act as
    operators or cause a syntax error.
    """
    terms = _query_words(query_text)
    if not terms:
        return None
    return " ".join(terms)


def _fallback_terms(query_text: str) -> list[str]:
    """Distinct words for the any-word search: same cut as `_build_tsquery`, at most 8.

    Words that contain a digit (a number, `INV-10432`, `KX-7`) get a place first,
    then the other words in order, so a code at the end of a long question is not
    lost. The chosen words keep their order in the query.

    Not `_extract_key_terms`: that one drops numbers and pieces under 3 letters
    and splits a code like INV-10432 apart, which is what this search must not do.
    """
    seen: set[str] = set()
    words: list[str] = []
    for word in _query_words(query_text):
        key = word.strip(string.punctuation).lower()
        if key not in seen:
            seen.add(key)
            words.append(word)
    with_digit = [i for i, w in enumerate(words) if any(ch.isdigit() for ch in w)]
    digit_places = set(with_digit)
    others = [i for i in range(len(words)) if i not in digit_places]
    chosen = sorted((with_digit + others)[:_FALLBACK_MAX_WORDS])
    return [words[i] for i in chosen]


async def log_query(
    query_text: str,
    space_ids: list[int] | None,
    results: list[SearchResult],
    latency_ms: int,
) -> None:
    """Write to query_log for observability."""
    # The callers pass the raw query. A lone surrogate cannot be encoded for
    # the insert, so the log holds the cleaned text.
    query_text = clean_query_text(query_text)
    try:
        await execute_query(
            """INSERT INTO query_log
                   (query_text, space_ids, result_count, top_similarity, latency_ms)
               VALUES (%s, %s, %s, %s, %s)""",
            (
                query_text,
                space_ids or None,
                len(results),
                results[0].similarity if results else None,
                latency_ms,
            ),
        )
    except Exception:
        logger.exception("Failed to log query")


# Below this, a search's best hit is not really an answer to what was asked.
#
# Measured against a seeded corpus rather than chosen: questions the corpus
# could genuinely answer scored 0.51-0.58 at rank 1, while questions in the
# same domain with no real answer present, and questions about nothing in the
# corpus at all, scored 0.03-0.28. 0.35 sits in the empty gap between those
# two groups, so it separates them without cutting through either.
#
# The gap moves with the embedding model, so this travels with
# all-MiniLM-L6-v2 and would need re-measuring if that changed.
WEAK_MATCH_SIMILARITY = 0.35

# Matches the window memory_status and memory://stats already report over.
SEARCH_QUALITY_WINDOW_HOURS = 24


@dataclass(frozen=True)
class SearchQuality:
    """Aggregate of how well recent searches matched."""

    queries: int
    avg_top_similarity: float | None
    weak_matches: int
    empty_results: int


async def recent_search_quality(
    window_hours: int = SEARCH_QUALITY_WINDOW_HOURS,
) -> SearchQuality:
    """Summarise how well searches in the recent window matched.

    Averages each search's best hit rather than the mean of its top-K. Search
    returns up to `limit` rows whatever the corpus holds, so ranks below the
    first are padding on a small or narrow vault: averaging down the ranks
    measures how many rows were asked for as much as how well they matched,
    and drags a good query below a bad one. The best hit is the part that
    answers "did this find the thing".

    Empty searches are counted, not averaged. `top_similarity` is NULL when a
    search returned nothing, and AVG skips NULLs — so without a separate count
    a vault answering nothing at all would report the average of the few
    searches that did match, and look healthy.
    """
    row = await fetch_one(
        """SELECT COUNT(*)                                        AS queries,
                  AVG(top_similarity)                             AS avg_top,
                  COUNT(*) FILTER (WHERE top_similarity < %s)     AS weak,
                  COUNT(*) FILTER (WHERE result_count = 0)        AS empty
           FROM query_log
           WHERE created_at >= now() - make_interval(hours => %s)""",
        (WEAK_MATCH_SIMILARITY, window_hours),
    )

    if not row or not row["queries"]:
        return SearchQuality(queries=0, avg_top_similarity=None, weak_matches=0, empty_results=0)

    avg_top = row["avg_top"]
    return SearchQuality(
        queries=row["queries"],
        avg_top_similarity=round(float(avg_top), 4) if avg_top is not None else None,
        weak_matches=row["weak"] or 0,
        empty_results=row["empty"] or 0,
    )


async def resolve_space_names(names: list[str]) -> tuple[list[int], list[str]]:
    """Convert space names to ids, and say which names no space has.

    Returns (ids, unknown names, each once, in the order given). One query,
    however many names are asked for. An empty list of ids means "no space",
    never "every space".
    """
    if not names:
        return [], []
    rows = await fetch_all(
        "SELECT id, name FROM memory_spaces WHERE name = ANY(%s)", (list(names),)
    )
    found = {row["name"]: row["id"] for row in rows}
    wanted = list(dict.fromkeys(names))
    ids = [found[name] for name in wanted if name in found]
    return ids, [name for name in wanted if name not in found]

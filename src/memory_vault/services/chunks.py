"""Listing chunks — one query behind `GET /api/chunks` and the MCP `list_memories` tool."""

from __future__ import annotations

import json
from uuid import UUID

from memory_vault.models.db import fetch_all, fetch_one


def parse_metadata(raw) -> dict:
    """A chunk's metadata as a dict, whether the driver returned JSON text or an object."""
    meta = raw or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (json.JSONDecodeError, TypeError):
            meta = {}
    return meta


async def list_chunk_rows(
    *,
    space: str | None = None,
    entity_id: UUID | None = None,
    limit: int = 50,
    offset: int = 0,
    sort: str = "recent",
    include_forgotten: bool = False,
) -> tuple[list[dict], int]:
    """One page of chunks, plus the total matching the filters.

    Callers validate the ranges of `limit`, `offset` and `sort`.
    """
    where: list[str] = []
    params: list = []

    if not include_forgotten:
        where.append("(c.metadata->>'forgotten')::boolean IS NOT TRUE")

    if space is not None:
        where.append("ms.name = %s")
        params.append(space)

    if entity_id is not None:
        # EXISTS rather than a join. Since #110 an entity gets one mention row
        # per occurrence, so a chunk naming it three times joins to three rows
        # — the same chunk three times in the list and a count inflated past
        # the number of chunks that exist. EXISTS asks the question actually
        # being asked ("is it mentioned here at all") and stops at the first
        # hit, so no DISTINCT is needed and the row shape is unchanged.
        #
        # `entity_mentions` directly, not the `live_entity_mentions` view: the
        # view hardcodes `forgotten IS NOT TRUE`, which would quietly override
        # `include_forgotten=true` for entity-filtered queries only. Forgotten
        # chunks stay hidden by default through the clause above, so the two
        # parameters keep agreeing.
        where.append(
            "EXISTS (SELECT 1 FROM entity_mentions em "
            "WHERE em.chunk_id = c.id AND em.entity_id = %s)"
        )
        params.append(entity_id)

    where_sql = "WHERE " + " AND ".join(where) if where else ""
    # `id` last: a file import inserts all its parts in one transaction, so they
    # share one timestamp, and without a tie-breaker the database may order
    # them differently for each page, repeating some memories and skipping others.
    order_sql = (
        "ORDER BY c.created_at DESC, c.id DESC"
        if sort == "recent"
        else "ORDER BY c.importance DESC, c.created_at DESC, c.id DESC"
    )

    # nosec B608 — `where_sql` is composed from a closed list of literal
    # template strings ("ms.name = %s", etc.); user values flow through %s
    # parameters in `params`. No user-controlled SQL fragments.
    total_row = await fetch_one(
        f"""SELECT COUNT(*) AS n
            FROM chunks c JOIN memory_spaces ms ON ms.id = c.space_id
            {where_sql}""",  # nosec B608
        tuple(params) if params else None,
    )
    total = int(total_row["n"]) if total_row else 0

    # nosec B608 — same as above; `order_sql` is also drawn from a closed
    # set of literal templates picked by the validated `sort` enum.
    rows = await fetch_all(
        f"""SELECT c.id, c.content, c.source, c.speaker, c.importance,
                   c.created_at, c.metadata, ms.name AS space
            FROM chunks c JOIN memory_spaces ms ON ms.id = c.space_id
            {where_sql}
            {order_sql}
            LIMIT %s OFFSET %s""",  # nosec B608
        tuple([*params, limit, offset]),
    )

    return rows, total

"""
Maintenance operations: purging forgotten memories and warming the vector index.

One home for the queries that the CLI, the scheduler and the MCP server run.
Keeping them here means the scheduler does not have to import
`memory_vault.mcp.server` (and its start-up side effects), and a test of one
caller exercises the same query the others run.

Deleting is for the CLI and the scheduler only. The MCP tool `purge_forgotten`
calls `count_matching_forgotten` and deletes nothing: an agent that reads a
recalled memory can be steered by text inside it.

Neither function opens or closes the connection pool. The caller owns it.
"""

from __future__ import annotations

import time

from memory_vault.config import settings
from memory_vault.models import db

DEFAULT_PURGE_AGE_DAYS = 30

# Named rather than inlined so a test can EXPLAIN the exact statement that
# runs. Asserting on a copy of the SQL would keep passing if this one stopped
# using the index.
WARM_INDEX_SQL = "SELECT id FROM chunks ORDER BY embedding <=> %s::vector LIMIT 1"


# The age rule, written once. A purge deletes the rows it selects and the MCP
# count counts them, so the count cannot drift from what a purge removes.
FORGOTTEN_AT_LEAST_DAYS_OLD = """(metadata->>'forgotten')::boolean IS TRUE
             AND (metadata->>'forgotten_at')::timestamptz
                 <= now() - make_interval(days => %s)"""

# Graph rows clean themselves up: entity_mentions.chunk_id and
# relationships.chunk_id are both ON DELETE CASCADE.
PURGE_SQL = "DELETE FROM chunks WHERE " + FORGOTTEN_AT_LEAST_DAYS_OLD
COUNT_MATCHING_SQL = "SELECT COUNT(*) AS n FROM chunks WHERE " + FORGOTTEN_AT_LEAST_DAYS_OLD


async def purge_forgotten_memories(older_than_days: int) -> dict[str, int]:
    """Permanently delete memories forgotten at least `older_than_days` ago.

    Returns the number purged and the number of forgotten memories that remain.
    Raises on a database error. Checking the age is the caller's job: the CLI
    accepts 0, the scheduler allows 7 to 3650. The MCP tool does not call this.
    """
    purged = await db.execute_query(PURGE_SQL, (older_than_days,))

    remaining = await db.fetch_one(
        """SELECT COUNT(*) AS n FROM chunks
           WHERE (metadata->>'forgotten')::boolean IS TRUE"""
    )

    return {"purged": purged, "remaining": int(remaining["n"]) if remaining else 0}


async def count_matching_forgotten(older_than_days: int) -> int:
    """How many forgotten memories a purge of `older_than_days` would delete.

    Read only. The same condition as `purge_forgotten_memories`.
    """
    row = await db.fetch_one(COUNT_MATCHING_SQL, (older_than_days,))
    return int(row["n"]) if row else 0


async def warm_index() -> int:
    """Run one nearest-neighbour query so the HNSW index is paged in.

    Returns the elapsed milliseconds. Raises if the query fails, so a caller
    that records outcomes (the scheduler) can see a failure. `memory-vault
    warm-index` catches it, because a start-up script must not refuse to boot
    over an optimisation. Does not close the pool.
    """
    zero_vector = "[" + ",".join(["0"] * settings.embedding_dimensions) + "]"
    start = time.perf_counter()
    await db.fetch_all(WARM_INDEX_SQL, (zero_vector,))
    return int((time.perf_counter() - start) * 1000)

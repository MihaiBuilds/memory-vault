"""
Maintenance operations: purging forgotten memories and warming the vector index.

One home for the queries that the CLI, the MCP server and the scheduler all
run. Keeping them here means the scheduler does not have to import
`memory_vault.mcp.server` (and its start-up side effects), and a test of one
caller exercises the same query the others run.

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


async def purge_forgotten_memories(older_than_days: int) -> dict[str, int]:
    """Permanently delete memories forgotten at least `older_than_days` ago.

    Returns the number purged and the number of forgotten memories that remain.
    Raises on a database error. Checking the age is the caller's job: the MCP
    tool and the CLI accept 0, the scheduler allows 7 to 3650.
    """
    # Graph rows clean themselves up: entity_mentions.chunk_id and
    # relationships.chunk_id are both ON DELETE CASCADE.
    purged = await db.execute_query(
        """DELETE FROM chunks
           WHERE (metadata->>'forgotten')::boolean IS TRUE
             AND (metadata->>'forgotten_at')::timestamptz
                 <= now() - make_interval(days => %s)""",
        (older_than_days,),
    )

    remaining = await db.fetch_one(
        """SELECT COUNT(*) AS n FROM chunks
           WHERE (metadata->>'forgotten')::boolean IS TRUE"""
    )

    return {"purged": purged, "remaining": int(remaining["n"]) if remaining else 0}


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

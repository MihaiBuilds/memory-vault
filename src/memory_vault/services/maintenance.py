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

import asyncio
import logging
import time

import psycopg.errors

from memory_vault.config import settings
from memory_vault.models import db

logger = logging.getLogger(__name__)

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

# Graph rows follow their memory: entity_mentions.chunk_id and
# relationships.chunk_id are both ON DELETE CASCADE. The entities themselves do
# not, so a purge removes the ones that nothing uses any more (see
# `_purge_once`).
COUNT_MATCHING_SQL = "SELECT COUNT(*) AS n FROM chunks WHERE " + FORGOTTEN_AT_LEAST_DAYS_OLD

# The memories a purge would delete, and the spaces they are in.
_SPACES_WITH_PURGEABLE_SQL = (
    "SELECT DISTINCT space_id FROM chunks WHERE " + FORGOTTEN_AT_LEAST_DAYS_OLD
)

# Locks the memory rows to delete. Re-reads the age rule and the space once the
# lock is held, so a memory that was moved or un-forgotten while this waited is
# not deleted.
_LOCK_PURGEABLE_SQL = (
    "SELECT id, space_id FROM chunks WHERE space_id = ANY(%s) AND "
    + FORGOTTEN_AT_LEAST_DAYS_OLD
    + " ORDER BY id FOR UPDATE"
)

# Entities in `spaces` that no memory outside `chunks` mentions or links to:
# the ones that nothing will use once those memories are gone. Locked in id
# order, which is the order `merge_entities` takes them in.
_LOCK_UNUSED_ENTITIES_SQL = """SELECT e.id FROM entities e
    WHERE e.space_id = ANY(%s)
      AND NOT EXISTS (SELECT 1 FROM entity_mentions m
                      WHERE m.entity_id = e.id
                        AND (m.chunk_id IS NULL OR m.chunk_id <> ALL(%s)))
      AND NOT EXISTS (SELECT 1 FROM relationships r
                      WHERE (r.source_entity_id = e.id OR r.target_entity_id = e.id)
                        AND (r.chunk_id IS NULL OR r.chunk_id <> ALL(%s)))
    ORDER BY e.id
    FOR UPDATE OF e"""

# The same "in use" rule as `delete_space` (services/spaces.py): a mention or a
# relationship, from any memory in any space, forgotten or not, points at it.
# A separate statement from the one that locked the rows, so it reads what
# other sessions have committed in the meantime: a write that reused one of
# these entities while this waited for its lock has made it in use again.
_DELETE_UNUSED_ENTITIES_SQL = """DELETE FROM entities e
    WHERE e.id = ANY(%s)
      AND NOT EXISTS (SELECT 1 FROM entity_mentions m WHERE m.entity_id = e.id)
      AND NOT EXISTS (SELECT 1 FROM relationships r
                      WHERE r.source_entity_id = e.id OR r.target_entity_id = e.id)"""

# Tries in all for one purge that ends in a deadlock (see `_purge_once`).
MAX_TRIES = 3


async def _backoff(attempt: int) -> None:
    """Wait a moment before the next try, so the two sessions do not meet again."""
    await asyncio.sleep(0.05 * attempt)


async def _purge_once(older_than_days: int) -> dict[str, int]:
    """One try of the purge, in one transaction.

    Deletes the memories and then the entities that no memory uses any more.
    Entities in a space that lost no memory are left alone.

    Locks, in the order written down in `extraction.graph_writer` (space, then
    memory, then entities by id), so that it takes turns with a graph write, a
    merge and a space delete, and does not deadlock with a move:

    1. The rows of the spaces that hold something to purge, FOR NO KEY UPDATE,
       in id order. A graph write and a merge take the same lock in the same
       mode, so in one of these spaces the purge and they run one after the
       other, and nothing waits in a space that has nothing to purge. A
       purge of several spaces holds them all until it ends, and the id order
       keeps two purges from waiting for each other. A purge runs in the
       command line or the scheduler, never in the process that serves
       requests, so it does not use the queue inside a process
       (`services/graph_turns.py`) that the writes and merges of that process
       wait in; it only holds the rows, and their writes for its spaces wait in
       their own process without using its connection pool. `delete_space` takes the
       row FOR UPDATE, so a delete of the space waits for this purge, and then
       finds the space empty.
    2. The memory rows, FOR UPDATE. A graph write or a move holds its memory
       row FOR NO KEY UPDATE and these conflict: the purge waits for it, then
       looks again, and a memory that moved out meanwhile is left alone. A
       write that arrives later waits for the purge, then finds the memory gone.
    3. The entities that nothing outside those memories uses, FOR UPDATE, in id
       order, before any memory is deleted. Deleting a memory removes its
       mention rows, and `merge_entities` locks entities and then touches
       mention rows. A merge and a graph write in one of these spaces are
       already held back by step 1, but locking the entities before the mention
       rows are touched keeps the same order for a path that holds entity rows
       without the space row. Locked first, the purge never waits for an
       entity while holding a mention row.
    4. The memories are deleted, and then the entities that are still not in
       use, checked again by a statement of its own (see
       `_DELETE_UNUSED_ENTITIES_SQL`). An entity that something used while the
       purge waited is in use again and stays. A graph write in one of these
       spaces waits for this purge at step 1; when the purge is over it finds
       the entities it removed gone and creates them again.

    A move of a purgeable memory meets the purge at the memory row (step 2),
    before either touches its mention rows. The retry in
    `purge_forgotten_memories` is a safety net: if Postgres ends this try with
    a deadlock error, from a lock order that is not written down here, the
    whole purge runs again in a new transaction.
    """
    pool = await db.get_pool()
    async with pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(_SPACES_WITH_PURGEABLE_SQL, (older_than_days,))
            space_ids = sorted(int(r["space_id"]) for r in await cur.fetchall())
            if not space_ids:
                return {"purged": 0, "entities_removed": 0}

            await conn.execute(
                "SELECT id FROM memory_spaces WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE",
                (space_ids,),
            )

            cur = await conn.execute(_LOCK_PURGEABLE_SQL, (space_ids, older_than_days))
            rows = await cur.fetchall()
            if not rows:
                return {"purged": 0, "entities_removed": 0}
            chunk_ids = [r["id"] for r in rows]
            spaces_of_chunks = sorted({int(r["space_id"]) for r in rows})

            cur = await conn.execute(
                _LOCK_UNUSED_ENTITIES_SQL, (spaces_of_chunks, chunk_ids, chunk_ids)
            )
            entity_ids = [r["id"] for r in await cur.fetchall()]

            cur = await conn.execute("DELETE FROM chunks WHERE id = ANY(%s)", (chunk_ids,))
            purged = cur.rowcount

            removed = 0
            if entity_ids:
                cur = await conn.execute(_DELETE_UNUSED_ENTITIES_SQL, (entity_ids,))
                removed = cur.rowcount

    return {"purged": purged, "entities_removed": removed}


async def purge_forgotten_memories(older_than_days: int) -> dict[str, int]:
    """Permanently delete memories forgotten at least `older_than_days` ago.

    Also deletes the graph entities that no memory uses any more once they are
    gone, in the spaces they were in. The search history is not touched.

    Returns the number of memories purged and the number of forgotten memories
    that remain. The number of entities removed is logged. Raises on a database
    error. A deadlock with another session is tried again, in a new transaction,
    up to MAX_TRIES in all. Checking the age is the caller's job: the CLI accepts
    0, the scheduler allows 7 to 3650. The MCP tool does not call this.
    """
    for attempt in range(1, MAX_TRIES + 1):
        try:
            result = await _purge_once(older_than_days)
            break
        except psycopg.errors.DeadlockDetected:
            if attempt == MAX_TRIES:
                raise
            logger.warning(
                "Deadlock in the purge - try %s of %s failed, trying again", attempt, MAX_TRIES
            )
            await _backoff(attempt)

    remaining = await db.fetch_one(
        """SELECT COUNT(*) AS n FROM chunks
           WHERE (metadata->>'forgotten')::boolean IS TRUE"""
    )

    if result["entities_removed"]:
        logger.info(
            "Purge removed %s graph entities that no memory used any more",
            result["entities_removed"],
        )

    return {"purged": result["purged"], "remaining": int(remaining["n"]) if remaining else 0}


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

"""
Persist extracted entities and relationships to the knowledge graph tables.

All writes for a single chunk happen in one transaction separate from the
chunk insert itself. If any write in the graph transaction fails, the
whole graph transaction is rolled back but the chunk remains — the
chunk is always more important than its graph annotations.
"""

from __future__ import annotations

import asyncio
import logging

import psycopg.errors

from memory_vault.extraction.spacy_extractor import Entity, Relationship
from memory_vault.models.db import get_pool
from memory_vault.services.graph_turns import graph_turn

logger = logging.getLogger(__name__)

# Lock order for everything that writes or deletes graph rows, and the one
# place it is written down:
#
#   1. the memory_spaces row of the entities' space,
#   2. then the chunk row of the memory being written,
#   3. then entity rows that already exist, in id order,
#   4. then the other entity rows, in (lower(name), type) order,
#   5. then mention and relationship rows.
#
# Why each step is there:
#
# - Space row. A graph write, an entity merge and a purge take it FOR NO KEY
#   UPDATE, and `delete_space` takes it FOR UPDATE and only then looks at
#   entities. Both modes conflict with FOR NO KEY UPDATE. So in one space these
#   paths take turns: the second one waits at this row, before it holds any
#   entity row, and two of them never hold entity rows of the space at the same
#   time. That rules out a cycle between them over entity rows, however late
#   an entity they both need shows up. A delete is always first or last, never
#   in between. Other spaces do not wait. Neither does storing a memory or
#   moving one into the space: their foreign-key check takes the row FOR KEY
#   SHARE, which FOR NO KEY UPDATE does not conflict with. The lock also closes
#   a lost-write race: a write that updates an existing entity touches no space
#   row, so without it its mention could commit just after the delete counted
#   the space as unused.
#   Waiting at the database holds a pool connection, so the writes and merges
#   of one process first queue inside the process (`services/graph_turns.py`):
#   one at a time per space, and a few at a time over all spaces. That keeps a
#   held space row from using up the pool and stopping every other request. It
#   is not a lock the other steps depend on: the space row is what keeps writers
#   apart across processes (the command line, the scheduler, a second app
#   process), and a purge, which runs in such a process, only takes the row.
# - Chunk row. The write takes it FOR NO KEY UPDATE, and only if the chunk is
#   still in the space the extraction was started for. `move_chunk` locks the
#   same row the same way before it changes `space_id`, so a move cannot slip in
#   between the check and the commit of the write: it waits for the write, or the
#   write finds the chunk gone from its space and writes nothing, and the
#   extraction the move started covers the new space. The mode also conflicts
#   with itself, which FOR SHARE would not: two writes for one memory take turns,
#   and the second finds the first one's links and stops, so they are not
#   written twice (a memory moved away and back during one extraction is
#   extracted twice for the same space). FOR KEY SHARE would be too weak: it
#   does not conflict with the move. The row comes before every entity row so
#   that the move, which never locks entities, cannot be part of a cycle.
# - Existing entities, by id. `merge_entities` locks its two entities in id
#   order. The writer locks every entity it names that already exists with one
#   `ORDER BY id FOR NO KEY UPDATE` before it inserts anything, in the same
#   order. With the space row this is a second line: it keeps the order the
#   same for any path that holds entity rows without the space row.
# - New entities, by (lower(name), type). Every writer inserts in the same
#   sorted order, so two writes that name the same new entities never wait for
#   each other's uncommitted rows in opposite order.
#
# A path that deletes entities, such as a purge that removes the ones no memory
# uses any more, follows the same order: space rows, then its chunk rows, then
# `SELECT ... ORDER BY id FOR UPDATE` on the entities it will remove and the
# delete of them, then the rest.
#
# Other paths: `merge_entities` follows steps 1 and 3 (see services/graph.py).
# `move_chunk` locks the chunk row, then the target space row (the foreign-key
# check of its update, FOR KEY SHARE) and then mention and relationship rows; it
# never locks an entity row and never takes a space row in a mode that conflicts
# with the one above, so the only thing it can wait for on a space row is a
# delete (see services/spaces.py). The writer takes the space row before the
# chunk row and `move_chunk` the other way round, but a delete never waits for a
# chunk row, so there is no cycle.
#
# The retry is a safety net, not the plan. A write that Postgres ends with a
# deadlock error is tried again as a whole (up to MAX_TRIES tries in all, each
# in a new transaction, after a new turn, that repeats every check above; between
# two tries nothing is held), and only then is the
# failure logged and the memory kept without links. The paths above take turns
# in a space, so no deadlock among them is known; the retry is for a lock order
# that is not written down here, such as a path added later or a session that
# does not belong to the application. One place the order does not cover is
# the mention rows that a merge updates and a move deletes: a merge and a move
# of a memory that mentions the merged entities reach them in orders of their
# own. Neither of those two is tried again.


async def _lock_existing_entities(conn, space_id: int, ordered: list[Entity]) -> None:
    """Lock the entities named in `ordered` that already exist, in id order.

    The order `merge_entities` uses. One statement, so the locks are taken in
    the order of its ORDER BY.
    """
    await conn.execute(
        """SELECT e.id FROM entities e
           WHERE e.space_id = %s
             AND (lower(e.name), e.type) IN (
                 SELECT lower(k.n), k.t
                 FROM unnest(%s::text[], %s::text[]) AS k(n, t))
           ORDER BY e.id
           FOR NO KEY UPDATE""",
        (space_id, [e.name for e in ordered], [e.type for e in ordered]),
    )


# Tries in all for one graph write that ends in a deadlock (see the lock order).
MAX_TRIES = 3

# A name of more bytes than this may not fit into the index on names, which holds
# about 2,700. Such a name gets a savepoint, so that it cannot undo the others.
_SURELY_FITS_BYTES = 1_000


async def _backoff(attempt: int) -> None:
    """Wait a moment before the next try, so the two sessions do not meet again."""
    await asyncio.sleep(0.05 * attempt)


async def write_graph_for_chunk(
    chunk_id: str,
    space_id: int,
    entities: list[Entity],
    relationships: list[Relationship],
) -> None:
    """Write entities, mentions, and relationships for one chunk atomically.

    Logs and swallows exceptions — the chunk is already persisted; a
    failed graph write must not break ingestion. A deadlock with another
    writer is tried again, in a new transaction, up to MAX_TRIES in all; any
    other error is not.
    """
    if not entities:
        return
    for attempt in range(1, MAX_TRIES + 1):
        try:
            # Wait for the turn in this process before asking the pool for a
            # connection (see services/graph_turns.py). Between two tries
            # neither the turn nor a connection is held.
            async with graph_turn(space_id):
                await _write_once(chunk_id, space_id, entities, relationships)
            return
        except psycopg.errors.DeadlockDetected:
            if attempt == MAX_TRIES:
                logger.exception(
                    "Graph write failed for chunk %s (space %s) after %s tries — "
                    "chunk retained, graph data absent",
                    chunk_id,
                    space_id,
                    MAX_TRIES,
                )
                return
            logger.warning(
                "Deadlock in the graph write for chunk %s (space %s) - try %s of %s failed, "
                "trying again",
                chunk_id,
                space_id,
                attempt,
                MAX_TRIES,
            )
            await _backoff(attempt)


async def _upsert_entity(conn, space_id: int, ent: Entity) -> str:
    cur = await conn.execute(
        """INSERT INTO entities (name, type, space_id)
           VALUES (%s, %s, %s)
           ON CONFLICT (lower(name), type, space_id)
           DO UPDATE SET name = entities.name
           RETURNING id""",
        (ent.name, ent.type, space_id),
    )
    return (await cur.fetchone())["id"]


async def _write_once(
    chunk_id: str,
    space_id: int,
    entities: list[Entity],
    relationships: list[Relationship],
) -> None:
    """One try of the graph write, in one transaction. Raises DeadlockDetected."""
    if not entities:
        return

    try:
        pool = await get_pool()
        async with pool.connection() as conn:
            try:
                # 0. Take the space row first (see the lock order above). If
                #    the space is already gone, a delete committed first and
                #    there is nothing to attach the entities to.
                cur = await conn.execute(
                    "SELECT id FROM memory_spaces WHERE id = %s FOR NO KEY UPDATE",
                    (space_id,),
                )
                if await cur.fetchone() is None:
                    await conn.rollback()
                    logger.warning(
                        "Space %s no longer exists - graph write skipped for chunk %s",
                        space_id,
                        chunk_id,
                    )
                    return

                # 0b. The chunk row, if it is still in the space this
                #     extraction was started for (see the lock order above).
                #     A memory that moved while its entities were being found
                #     was extracted again for its new space by the move; this
                #     older extraction must not write into the old one.
                cur = await conn.execute(
                    "SELECT id FROM chunks WHERE id = %s AND space_id = %s FOR NO KEY UPDATE",
                    (chunk_id, space_id),
                )
                if await cur.fetchone() is None:
                    await conn.rollback()
                    logger.info(
                        "Chunk %s is not in space %s any more - graph write skipped",
                        chunk_id,
                        space_id,
                    )
                    return

                # A memory moved away and back during one extraction is
                # extracted three times for two spaces. The links are written
                # by whichever of the extractions for the space it now lives
                # in comes first; the later ones find them and stop.
                cur = await conn.execute(
                    "SELECT 1 FROM entity_mentions WHERE chunk_id = %s LIMIT 1",
                    (chunk_id,),
                )
                if await cur.fetchone() is not None:
                    await conn.rollback()
                    logger.info("Chunk %s already has graph links - graph write skipped", chunk_id)
                    return

                # 1a. Lock the entities that already exist, in id order, the
                #     order `merge_entities` uses.
                ordered = sorted(entities, key=lambda e: (e.name.lower(), e.type))
                await _lock_existing_entities(conn, space_id, ordered)

                # 1b. Upsert every entity in a fixed order, collecting id by
                #     (lower(name), type). An entity keeps the name it was
                #     stored with: the sort is stable, so of two new spellings
                #     the first one in the text is stored. The update sets the
                #     name to its own value, to lock the row and return its id.
                entity_ids: dict[tuple[str, str], str] = {}
                too_long: set[tuple[str, str]] = set()
                for ent in ordered:
                    key = (ent.name.lower(), ent.type)
                    if key in too_long:
                        continue
                    if len(ent.name.encode()) <= _SURELY_FITS_BYTES:
                        entity_ids[key] = await _upsert_entity(conn, space_id, ent)
                        continue
                    try:
                        async with conn.transaction():
                            entity_ids[key] = await _upsert_entity(conn, space_id, ent)
                    except psycopg.errors.ProgramLimitExceeded:
                        too_long.add(key)
                        logger.info(
                            "A name in chunk %s is too long for the index and is left out",
                            chunk_id,
                        )
                entities = [e for e in entities if (e.name.lower(), e.type) not in too_long]

                # 2. One entity_mentions row per extracted entity occurrence.
                for ent in entities:
                    entity_id = entity_ids[(ent.name.lower(), ent.type)]
                    await conn.execute(
                        """INSERT INTO entity_mentions
                               (entity_id, chunk_id, start_offset, end_offset)
                           VALUES (%s, %s, %s, %s)""",
                        (entity_id, chunk_id, ent.start, ent.end),
                    )

                # 3. Relationships (M7: only `related_to` from co-occurrence).
                #    Extractor returns pairs keyed by entity name; resolve to ids.
                #    Entity type is needed to disambiguate — the extractor pairs
                #    entities within a single chunk, so both sides always exist
                #    in entity_ids. We look up by name alone because co-occurrence
                #    pairs don't carry type info; collisions within a chunk on
                #    (name, different type) are rare and fall back to skipping.
                name_to_ids: dict[str, list[str]] = {}
                for ent in entities:
                    name_to_ids.setdefault(ent.name, []).append(
                        entity_ids[(ent.name.lower(), ent.type)]
                    )

                for rel in relationships:
                    source_ids = name_to_ids.get(rel.source_name, [])
                    target_ids = name_to_ids.get(rel.target_name, [])
                    if not source_ids or not target_ids:
                        continue
                    # Take the first match on each side. Same-name-different-type
                    # disambiguation is future work — rare enough to ignore for M7.
                    if source_ids[0] == target_ids[0]:
                        # Two spellings of one entity: an edge from it to
                        # itself is not a fact about anything.
                        continue
                    await conn.execute(
                        """INSERT INTO relationships
                               (source_entity_id, target_entity_id, type, chunk_id)
                           VALUES (%s, %s, %s, %s)""",
                        (source_ids[0], target_ids[0], rel.type, chunk_id),
                    )

                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
    except psycopg.errors.DeadlockDetected:
        raise
    except Exception:
        logger.exception(
            "Graph write failed for chunk %s (space %s) — chunk retained, graph data absent",
            chunk_id,
            space_id,
        )

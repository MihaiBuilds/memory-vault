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
# - Space row. `delete_space` locks it FOR UPDATE and only then looks at
#   entities, so it is always first. A graph write takes it FOR KEY SHARE. The
#   two modes conflict, so a write and a delete never hold entity rows at the
#   same time, which rules out a deadlock between them. Two writers do not
#   conflict (KEY SHARE does not conflict with KEY SHARE), so they do not wait
#   for each other. It also closes a lost-write race: a write that updates an
#   existing entity touches no space row, so without this lock its mention
#   could commit just after the delete counted the space as unused.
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
#   order. A writer that took the same rows in any other order could deadlock
#   with it, so the writer locks every entity it names that already exists
#   with one `ORDER BY id FOR NO KEY UPDATE` before it inserts anything.
# - New entities, by (lower(name), type). Two writers that insert the same new
#   names in opposite order wait for each other's uncommitted rows and
#   deadlock; every writer inserts in the same sorted order, so one of them
#   waits and then goes on.
#
# This order makes a deadlock between writers rare. It does not rule it out.
# One cycle remains: a writer looks for existing entities and finds none, so
# it holds no entity lock; another session then commits a new entity X; a
# second writer finds X, locks it as existing, and goes on to insert a name A
# that sorts before X. The first writer inserts A and waits for X, which the
# second holds, and the second waits for A, which the first has inserted. The
# existing rows are locked before the first insert, but a row that appears
# after that lookup is locked in the insert loop, after A. So the whole write
# is tried again when Postgres ends one of the two with a deadlock error (up to
# MAX_TRIES tries in all, each in a new transaction that repeats every check
# above), and only then is the failure logged and the memory kept without links.
#
# A path that deletes entities, such as a purge that removes the ones no memory
# uses any more, follows the same order: space row FOR KEY SHARE, then its chunk
# rows, then `SELECT ... ORDER BY id FOR UPDATE` on the entities it will remove
# and the delete of them, then the rest.
#
# Other paths: `merge_entities` follows steps 1 and 3 (see services/graph.py).
# `move_chunk` locks the chunk row, then the target space row (the foreign-key
# check of its update) and then mention and relationship rows; it never locks
# an entity row, so it cannot hold something the delete's cascade needs while
# waiting for one (see services/spaces.py). The writer takes the space row
# before the chunk row and `move_chunk` the other way round, but the only thing
# `move_chunk` waits for on a space row is a delete, and a delete never waits
# for a chunk row, so there is no cycle.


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
    for attempt in range(1, MAX_TRIES + 1):
        try:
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
                    "SELECT id FROM memory_spaces WHERE id = %s FOR KEY SHARE",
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
                #     (lower(name), type). The sort is stable, so for names
                #     that differ only in case the last one still wins.
                entity_ids: dict[tuple[str, str], str] = {}
                for ent in ordered:
                    cur = await conn.execute(
                        """INSERT INTO entities (name, type, space_id)
                           VALUES (%s, %s, %s)
                           ON CONFLICT (lower(name), type, space_id)
                           DO UPDATE SET name = EXCLUDED.name
                           RETURNING id""",
                        (ent.name, ent.type, space_id),
                    )
                    row = await cur.fetchone()
                    entity_ids[(ent.name.lower(), ent.type)] = row["id"]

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

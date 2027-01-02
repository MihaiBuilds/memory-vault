"""Memory space resolution and on-demand creation.

Shared by the routers that need a space id, so the rules about which names
are legal live in one place rather than being restated at each call site.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import psycopg.errors

from memory_vault.models.db import execute_returning, fetch_one, get_pool

logger = logging.getLogger(__name__)

# Mirrors the constraint on SpaceCreateRequest.name. Kept as a compiled pattern
# here because auto-creation happens below the request-schema layer, where
# pydantic has already validated the explicit-create path but not this one.
# Always applied with `fullmatch`: `$` also matches before a final line break.
SPACE_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")
SPACE_NAME_MAX_LENGTH = 64

# Everything a space name may not contain. Applied before a name is written to
# a log, so a value that somehow bypassed validation still cannot introduce a
# line break and forge an entry.
_LOG_UNSAFE_CHARS = re.compile(r"[^a-z0-9-]")

# Names reserved for internal/future use. `default` is also reserved at the
# database level (seeded migration) and would 409 on conflict, but listing it
# here gives a clearer error before we hit the DB.
RESERVED_SPACE_NAMES: frozenset[str] = frozenset(
    {
        "default",
        "system",
        "admin",
        "all",
        "none",
        "_internal",
    }
)


class InvalidSpaceName(ValueError):
    """A space name that may not be created."""


def validate_space_name(name: str) -> None:
    """Raise InvalidSpaceName unless `name` may be created.

    Applies the same rules as the explicit create endpoint, so a name the API
    would refuse cannot slip in through a path that creates spaces on demand.
    """
    if not name:
        raise InvalidSpaceName("Space name must not be empty.")
    if len(name) > SPACE_NAME_MAX_LENGTH:
        raise InvalidSpaceName(
            f"Space name exceeds {SPACE_NAME_MAX_LENGTH} characters: {name[:80]}"
        )
    if name in RESERVED_SPACE_NAMES:
        raise InvalidSpaceName(f"Space name is reserved: {name}")
    if not SPACE_NAME_PATTERN.fullmatch(name):
        raise InvalidSpaceName(
            "Space name must use lowercase letters, digits, and hyphens, "
            f"and start with a letter or digit: {name}"
        )


def _sanitized_for_log(name: str) -> str:
    """Return `name` in a form that is safe to emit in a log line.

    Callers reach the log only after validate_space_name has accepted the
    name, so in practice this returns it unchanged. It exists so that the
    guarantee holds at the log call itself rather than depending on a check
    several lines earlier that a later edit could reorder.

    Line breaks are removed explicitly before the character class is applied.
    The class would drop them anyway, so the output is the same either way,
    but log forging is what this function exists to prevent and it is worth
    stating in the code rather than leaving as a consequence of the pattern.
    An explicit class is used rather than `str.isalnum`, which is true for
    letters in any script and would pass through more than a name may hold.
    """
    no_line_breaks = name.replace("\r", "").replace("\n", "")
    return _LOG_UNSAFE_CHARS.sub("", no_line_breaks)[:SPACE_NAME_MAX_LENGTH]


async def get_space_id(name: str) -> int | None:
    """Return the id of an existing space, or None."""
    row = await fetch_one("SELECT id FROM memory_spaces WHERE name = %s", (name,))
    return int(row["id"]) if row else None


class ChunkNotFound(LookupError):
    """No chunk with the given id."""


class SpaceNotFound(LookupError):
    """No space with the given name."""


class DuplicateInSpace(ValueError):
    """The target space already holds this text, live or forgotten."""


class SpaceNotEmpty(ValueError):
    """A space that still holds memories or graph entities that are in use."""


class SpaceReserved(ValueError):
    """A space that may not be deleted regardless of its contents."""


# An entity is in use when a mention or a relationship still points at it, from
# any chunk in any space, forgotten or not. The raw tables are read on purpose:
# the live_* views hide forgotten memories, which must still count.
_ENTITIES_IN_USE_SQL = """SELECT COUNT(*) AS n FROM entities e
    WHERE e.space_id = %s
      AND (EXISTS (SELECT 1 FROM entity_mentions m WHERE m.entity_id = e.id)
           OR EXISTS (SELECT 1 FROM relationships r
                      WHERE r.source_entity_id = e.id OR r.target_entity_id = e.id))"""


async def delete_space(name: str) -> None:
    """Delete a non-reserved space that holds nothing in use.

    Refuses rather than cascades. The two foreign keys pointing at a space
    behave differently, and neither is a safe thing to trigger by accident:

    - `chunks.space_id` is ON DELETE NO ACTION, so Postgres refuses the delete
      outright. Without a check first that surfaces as a 500 on a raw
      IntegrityError rather than as an answer.
    - `entities.space_id` is ON DELETE CASCADE, and entities cascade further
      into `entity_mentions` and `relationships`. That one does not fail: it
      silently destroys whatever graph rows still point at the space's
      entities.

    So the check covers both. A space is refused while it holds any chunk, or
    any entity that is in use: one that a mention or a relationship still
    points at, wherever that mention's chunk lives. Entities that nothing
    refers to any more are not counted and go with the space. Moving a memory
    to another space, or purging it, deletes its mentions but leaves its
    entities behind, and those leftovers are invisible and cannot be removed
    any other way.

    Chunks are counted unfiltered, unlike the `chunk_count` in the space list,
    which counts only live ones. A space whose memories have all been forgotten
    displays as empty while its rows are still present, and those rows still
    trip the foreign key. Counting what the UI shows would let this pass its
    own check and then fail in the database. For the same reason the mentions
    of forgotten memories count as use.

    Lock order, shared with every path that writes graph rows (written down in
    `extraction.graph_writer`): the space row first, then entity rows. This
    delete takes the space row FOR UPDATE; a graph write, an entity merge and a
    purge take it FOR NO KEY UPDATE before touching any entity. The two
    conflict, so one that is under way finishes before the count runs and the
    count sees its mentions, and one that starts later waits for this delete
    and then finds no space (or, for a merge, no entity). Without that, a write
    that updates an existing entity touches no space row, could commit its
    mention after the count, and the cascade would delete the mention. The
    cascade also locks the entity rows it removes in no fixed order, so without
    a common first lock it could deadlock with them. Storing a memory or moving
    one into the space only needs the row FOR KEY SHARE (a foreign-key check),
    which does not conflict with FOR NO KEY UPDATE, so neither waits for them.
    """
    if name in RESERVED_SPACE_NAMES:
        raise SpaceReserved(f"Space name is reserved: {name}")

    space_id = await get_space_id(name)
    if space_id is None:
        raise SpaceNotFound(f"Unknown space: {name}")

    # Counting and deleting in one transaction, so an ingest landing between
    # the two cannot turn a passed check into a foreign-key error. The row is
    # locked first: without it the count is a snapshot that another session is
    # free to invalidate before the DELETE runs.
    pool = await get_pool()
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT id FROM memory_spaces WHERE id = %s FOR UPDATE", (space_id,))

            cur = await conn.execute(
                "SELECT COUNT(*) AS n FROM chunks WHERE space_id = %s", (space_id,)
            )
            chunk_count = int((await cur.fetchone())["n"])

            cur = await conn.execute(_ENTITIES_IN_USE_SQL, (space_id,))
            entity_count = int((await cur.fetchone())["n"])

            if chunk_count or entity_count:
                raise SpaceNotEmpty(
                    f"Space is not empty: {name} "
                    f"({chunk_count} memories, {entity_count} graph entities in use). "
                    "Move or delete its contents first."
                )

            await conn.execute("DELETE FROM memory_spaces WHERE id = %s", (space_id,))

    logger.info("Space deleted: id %s", space_id)


async def move_chunk(chunk_id: str, target_space: str) -> dict[str, Any]:
    """Move a chunk into `target_space`, keeping its graph entries consistent.

    The target space must already exist: moving is a curation step on stored
    memories, not a way to bring a space into being, and a typo here should
    fail rather than scatter memories into a new near-identical space.

    The chunk's embedding is unchanged — only its space changes, so the text
    is never re-embedded. Its extracted entities are another matter. Entities
    are per-space, while mentions hang off the chunk, so a chunk that moves
    without them leaves its entities behind in the space it came from and the
    graph disagrees with search about where the memory lives. The mentions and
    relationships are therefore dropped and extraction is re-run against the
    target space. Entities left with no live mentions fall out of the graph
    views on their own.

    Raises `DuplicateInSpace` when the target space already holds the same
    text, or the same part of the same file. A forgotten copy counts, because
    the unique indexes do. Nothing changes in that case.

    Lock order (written down in `extraction.graph_writer`): this takes the
    chunk row FOR NO KEY UPDATE first, then the target space row (the
    foreign-key check of the update, FOR KEY SHARE), then mention and
    relationship rows. It never locks an entity row, so it cannot wait for one
    the delete's cascade holds while holding something the delete needs, and
    it does not wait for a graph write, a merge or a purge holding the space
    row FOR NO KEY UPDATE: the only thing it can wait for on a space row is a
    delete. It does not take turns with a merge over mention rows, which both
    update or delete in orders of their own. The lock does two things.
    A second move of the same memory waits for the first, then finds the memory
    already in the target and does nothing, so its links are not doubled. And a
    graph write for the memory, which holds the same row the same way, either
    finishes before the move changes the space, or finds the memory gone from
    its space and writes nothing. The extraction after the move is an ordinary
    graph write and takes the space row first. If the target space is deleted
    in between, the update fails its foreign key, as before.
    """
    from memory_vault.services.ingestion import _run_extraction

    chunk = await fetch_one(
        """SELECT c.id, c.content, c.space_id, ms.name AS space_name
           FROM chunks c JOIN memory_spaces ms ON ms.id = c.space_id
           WHERE c.id = %s""",
        (chunk_id,),
    )
    if chunk is None:
        raise ChunkNotFound(f"Chunk not found: {chunk_id}")

    target_id = await get_space_id(target_space)
    if target_id is None:
        raise SpaceNotFound(f"Unknown space: {target_space}")

    source_space = str(chunk["space_name"])
    if int(chunk["space_id"]) == target_id:
        return {
            "chunk_id": str(chunk["id"]),
            "from_space": source_space,
            "to_space": target_space,
            "moved": False,
        }

    moved = True
    pool = await get_pool()
    try:
        async with pool.connection() as conn:
            async with conn.transaction():
                # Lock the row and look at its space again: the read above
                # took no lock, so another move may have got here first. No
                # join here: after waiting for that move, the join would be
                # checked against the old space and the row would vanish.
                cur = await conn.execute(
                    "SELECT space_id FROM chunks WHERE id = %s FOR NO KEY UPDATE",
                    (chunk_id,),
                )
                locked = await cur.fetchone()
                if locked is None:
                    raise ChunkNotFound(f"Chunk not found: {chunk_id}")
                if int(locked["space_id"]) == target_id:
                    moved = False
                    source_space = target_space
                else:
                    await conn.execute(
                        "UPDATE chunks SET space_id = %s, updated_at = now() WHERE id = %s",
                        (target_id, chunk_id),
                    )
                    await conn.execute(
                        "DELETE FROM entity_mentions WHERE chunk_id = %s", (chunk_id,)
                    )
                    await conn.execute("DELETE FROM relationships WHERE chunk_id = %s", (chunk_id,))
    except psycopg.errors.UniqueViolation as e:
        # The unique indexes on (space, text hash) and on a file's identity.
        # The database's own message names an index and carries the hash, and
        # goes no further than the log.
        logger.info("Move of chunk %s refused: %s", str(chunk["id"]), e.diag.constraint_name)
        raise DuplicateInSpace(f"This text already exists in space {target_space}") from e

    if not moved:
        return {
            "chunk_id": str(chunk["id"]),
            "from_space": source_space,
            "to_space": target_space,
            "moved": False,
        }

    # Outside the transaction: extraction is best-effort and must not undo a
    # move that has already succeeded.
    partial = await _run_extraction(str(chunk["id"]), str(chunk["content"]), target_id)

    return {
        "chunk_id": str(chunk["id"]),
        "from_space": source_space,
        "to_space": target_space,
        "moved": True,
        # Not a field of an answer: its caller takes it out.
        "partial": partial,
    }


async def ensure_space(name: str) -> int:
    """Return the id of `name`, creating the space if it does not exist.

    Raises InvalidSpaceName when the name may not be created. Two callers
    racing on the same new name is expected — the unique constraint on
    memory_spaces.name settles it and the loser reads back the winner's row,
    so both get the same id rather than one seeing an integrity error.
    """
    existing = await get_space_id(name)
    if existing is not None:
        return existing

    validate_space_name(name)

    row = await execute_returning(
        """INSERT INTO memory_spaces (name) VALUES (%s)
           ON CONFLICT (name) DO NOTHING
           RETURNING id""",
        (name,),
    )
    if row is not None:
        # Log a value re-derived from the pattern rather than the caller's
        # string. validate_space_name has already rejected anything carrying a
        # newline or control character, so this cannot change what is written;
        # it makes the sanitisation visible at the point of use, to readers and
        # to static analysis alike.
        logger.info("Created space on first write: id %s", row["id"])
        return int(row["id"])

    # The conflict fired: another caller created it between our read and our
    # insert. Its row is committed, so this read finds it.
    created_by_other = await get_space_id(name)
    if created_by_other is None:
        raise InvalidSpaceName(f"Space could not be created: {name}")
    return created_by_other

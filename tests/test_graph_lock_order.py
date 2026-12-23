"""
Lock order between deleting a space and the paths that write graph rows.

Deleting a space cascades into its entities, and the cascade locks each entity
row it removes, in no fixed order. A graph write locks entity rows too, in the
order the extractor found them. Two sessions that take the same rows in
different orders can deadlock, and a write that updates an existing entity
touches no space row, so it can also commit a mention just after the delete has
counted the space as unused.

The fixed order is: the space row first, then entity rows. `delete_space` takes
the space row FOR UPDATE; `write_graph_for_chunk` and `merge_entities` take it
FOR KEY SHARE before touching any entity. Those two modes conflict, and
KEY SHARE does not conflict with KEY SHARE, so writers still don't wait for
each other.

The writer also checks, under a lock on the chunk row, that the memory is still
in the space it was given. So a writer here always has its chunk in the space
it writes to, and a delete of that space is refused for the memory as well. The
tests that start a delete next to a writer therefore pin that the delete waits
for the writer's space lock and ends with the right answer; the cycles that
used to need a chunk living elsewhere are no longer reachable through the
writer, and the cascade against a merge is still tested below.

Every test here is driven by locks, never by sleeps. A helper session holds one
row to stop a real code path part-way, the tests wait until Postgres reports
the paths as blocked on a lock, and only then is the row released. Entities are
inserted with explicit ids so that the order the delete's cascade visits them
(table order, for a table this small) is the opposite of the order the other
side wants them, which is what makes the deadlock certain without the fixed
order instead of a matter of timing.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid

import psycopg
import pytest
import pytest_asyncio

from memory_vault.config import settings
from memory_vault.extraction.graph_writer import write_graph_for_chunk
from memory_vault.extraction.spacy_extractor import Entity, Relationship
from memory_vault.models.db import execute_query, fetch_one
from memory_vault.services.graph import merge_entities
from memory_vault.services.spaces import SpaceNotEmpty, delete_space, ensure_space

# Sorts before and after each other as uuids, so a merge that locks "in id
# order" takes LOW first.
LOW = "00000000-0000-0000-0000-00000000000a"
HIGH = "ffffffff-ffff-ffff-ffff-fffffffffffb"

TIMEOUT = 20


class _Scene:
    """One test's helper session and tasks, cleaned up even when the test fails.

    A helper session that is never released would leave the next test's
    TRUNCATE waiting for it forever.
    """

    def __init__(self) -> None:
        self._conn = None
        self.holder_pid: int | None = None
        self._tasks: list[asyncio.Task] = []

    async def hold(self, sql: str, params: tuple) -> None:
        # Its own connection, not one from the app's pool: the pool is small
        # and the code under test needs the connections it has.
        self._conn = await psycopg.AsyncConnection.connect(settings.database_url)
        self.holder_pid = self._conn.info.backend_pid
        await self._conn.execute(sql, params)

    async def release(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            await conn.rollback()
            await conn.close()

    def start(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.append(task)
        return task

    async def close(self) -> None:
        await self.release()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


@pytest_asyncio.fixture
async def scene():
    s = _Scene()
    yield s
    await s.close()


async def _wait_until_blocked(scene: _Scene, count: int) -> None:
    """Wait until `count` sessions are queued behind the helper's lock.

    Only sessions that are blocked by the helper session, directly or through
    another blocked session, are counted. A waiting session from anywhere else
    cannot stand in for one under test, so a test cannot go on before the
    sessions it drives are really in line.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TIMEOUT
    async with await psycopg.AsyncConnection.connect(
        settings.database_url, autocommit=True
    ) as watcher:
        while True:
            cur = await watcher.execute(
                """WITH RECURSIVE queued(pid) AS (
                       SELECT pid FROM pg_stat_activity
                       WHERE datname = current_database()
                         AND %s = ANY(pg_blocking_pids(pid))
                       UNION
                       SELECT a.pid FROM pg_stat_activity a
                       JOIN queued q ON q.pid = ANY(pg_blocking_pids(a.pid))
                       WHERE a.datname = current_database()
                   )
                   SELECT COUNT(*) FROM queued""",
                (scene.holder_pid,),
            )
            if (await cur.fetchone())[0] >= count:
                return
            assert loop.time() < deadline, f"fewer than {count} sessions ever queued on the lock"
            await asyncio.sleep(0.02)


async def _space(name: str) -> int:
    return await ensure_space(name)


async def _entity(space_id: int, name: str, entity_id: str | None = None) -> str:
    row = await fetch_one(
        "INSERT INTO entities (id, name, type, space_id) VALUES (%s, %s, 'Tool', %s) RETURNING id",
        (entity_id or str(uuid.uuid4()), name, space_id),
    )
    return str(row["id"])


async def _chunk(space_id: int) -> str:
    row = await fetch_one(
        "INSERT INTO chunks (space_id, content, chunk_index) VALUES (%s, 'a memory', 0) "
        "RETURNING id",
        (space_id,),
    )
    return str(row["id"])


async def _count(sql: str, params: tuple = ()) -> int:
    return int((await fetch_one(sql, params))["n"])


async def _space_exists(name: str) -> bool:
    return await fetch_one("SELECT id FROM memory_spaces WHERE name = %s", (name,)) is not None


def _ent(name: str, start: int = 0) -> Entity:
    return Entity(name=name, type="Tool", start=start, end=start + len(name))


def _no_failure_logged(caplog) -> None:
    failures = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert not failures, f"the graph write logged a failure: {failures}"


async def _run_all(*coros):
    return await asyncio.wait_for(asyncio.gather(*coros, return_exceptions=True), timeout=TIMEOUT)


class TestANewMentionIsNotLost:
    async def test_the_delete_sees_a_mention_that_commits_after_the_space_lock(self, scene, caplog):
        """
        The writer updates an existing entity, so it touches no space row. The
        helper holds the chunk row, which stops the writer when it inserts the
        mention, after it has locked everything it takes for the entity and
        before it commits. The delete then starts and the helper lets go.

        With the writer taking the space row first, the delete waits for it
        and its count sees the mention, so the delete is refused. Without that
        lock the delete counted before the mention existed, and the cascade
        then removed the entity and the mention the writer had just committed.
        """
        a_id = await _space("lk-new-a")
        b_id = await _space("lk-new-b")
        entity_id = await _entity(a_id, "Widget")
        chunk_id = await _chunk(a_id)

        await scene.hold("SELECT id FROM chunks WHERE id = %s FOR UPDATE", (chunk_id,))

        with caplog.at_level(logging.ERROR):
            writer = scene.start(write_graph_for_chunk(chunk_id, a_id, [_ent("Widget")], []))
            await _wait_until_blocked(scene, 1)
            deleter = scene.start(delete_space("lk-new-a"))
            await _wait_until_blocked(scene, 2)
            await scene.release()

            outcome = await _run_all(writer, deleter)

        assert isinstance(outcome[1], SpaceNotEmpty), outcome
        assert outcome[0] is None, outcome
        _no_failure_logged(caplog)

        assert await _space_exists("lk-new-a")
        assert await fetch_one("SELECT id FROM entities WHERE id = %s", (entity_id,)) is not None
        assert (
            await _count(
                "SELECT COUNT(*) AS n FROM entity_mentions WHERE entity_id = %s", (entity_id,)
            )
            == 1
        )


class TestWriterAndDeleteDoNotDeadlock:
    async def test_cycle_one_existing_entity_then_a_new_one(self, scene, caplog):
        """
        The writer upserts an existing entity and next inserts a new one, which
        needs the space row the delete holds; the delete's cascade needs the
        existing entity the writer holds. The helper holds the existing entity
        so that the writer is queued on it before the delete starts.
        """
        a_id = await _space("lk-c1-a")
        b_id = await _space("lk-c1-b")
        old = await _entity(a_id, "Alpha")
        chunk_id = await _chunk(a_id)

        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (old,))

        entities = [_ent("Alpha"), _ent("Beta", 10)]
        relationships = [Relationship("Alpha", "Beta", "related_to")]
        with caplog.at_level(logging.ERROR):
            writer = scene.start(write_graph_for_chunk(chunk_id, a_id, entities, relationships))
            await _wait_until_blocked(scene, 1)
            deleter = scene.start(delete_space("lk-c1-a"))
            await _wait_until_blocked(scene, 2)
            await scene.release()

            outcome = await _run_all(writer, deleter)

        assert isinstance(outcome[1], SpaceNotEmpty), f"delete: {outcome[1]!r}"
        assert outcome[0] is None, outcome
        _no_failure_logged(caplog)

        assert await _count("SELECT COUNT(*) AS n FROM entities WHERE space_id = %s", (a_id,)) == 2
        assert (
            await _count(
                "SELECT COUNT(*) AS n FROM entity_mentions WHERE chunk_id = %s", (chunk_id,)
            )
            == 2
        )
        assert (
            await _count("SELECT COUNT(*) AS n FROM relationships WHERE chunk_id = %s", (chunk_id,))
            == 1
        )
        assert await _space_exists("lk-c1-a")

    async def test_cycle_two_two_existing_entities_in_the_opposite_order(self, scene, caplog):
        """
        The writer upserts two existing entities in extraction order while the
        delete's cascade removes them in table order, the opposite one. Sorting
        inside the delete alone could not fix this, because the writer's order
        is not sorted.
        """
        a_id = await _space("lk-c2-a")
        b_id = await _space("lk-c2-b")
        second = await _entity(a_id, "Beta")  # first in the table
        first = await _entity(a_id, "Alpha")
        chunk_id = await _chunk(a_id)

        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (first,))

        entities = [_ent("Alpha"), _ent("Beta", 10)]
        with caplog.at_level(logging.ERROR):
            writer = scene.start(write_graph_for_chunk(chunk_id, a_id, entities, []))
            await _wait_until_blocked(scene, 1)
            deleter = scene.start(delete_space("lk-c2-a"))
            await _wait_until_blocked(scene, 2)
            await scene.release()

            outcome = await _run_all(writer, deleter)

        assert isinstance(outcome[1], SpaceNotEmpty), f"delete: {outcome[1]!r}"
        assert outcome[0] is None, outcome
        _no_failure_logged(caplog)

        for entity_id in (first, second):
            assert (
                await _count(
                    "SELECT COUNT(*) AS n FROM entity_mentions WHERE entity_id = %s", (entity_id,)
                )
                == 1
            )
        assert await _space_exists("lk-c2-a")

    async def test_a_delete_that_goes_through_leaves_the_writer_with_nothing_to_write(
        self, scene, caplog
    ):
        """
        The delete is first, holding the space row while it waits for an entity
        the helper holds. The writer arrives, and waits for the space row. When
        the delete commits, the writer finds no space and writes nothing, with
        no error logged, instead of failing a foreign key halfway through.
        """
        a_id = await _space("lk-go-a")
        b_id = await _space("lk-go-b")
        second = await _entity(a_id, "Beta")
        first = await _entity(a_id, "Alpha")
        chunk_id = await _chunk(b_id)

        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (first,))

        entities = [_ent("Alpha"), _ent("Beta", 10)]
        with caplog.at_level(logging.WARNING):
            deleter = scene.start(delete_space("lk-go-a"))
            await _wait_until_blocked(scene, 1)
            writer = scene.start(write_graph_for_chunk(chunk_id, a_id, entities, []))
            await _wait_until_blocked(scene, 2)
            await scene.release()

            outcome = await _run_all(writer, deleter)

        assert outcome == [None, None], outcome
        _no_failure_logged(caplog)
        assert not await _space_exists("lk-go-a")
        assert (
            await fetch_one("SELECT id FROM entities WHERE id = ANY(%s)", ([first, second],))
            is None
        )
        assert (
            await _count(
                "SELECT COUNT(*) AS n FROM entity_mentions WHERE chunk_id = %s", (chunk_id,)
            )
            == 0
        )


class TestWritersDoNotWaitForEachOther:
    async def test_a_writer_is_not_blocked_by_another_writer_holding_the_space(self, scene, caplog):
        """
        KEY SHARE does not conflict with KEY SHARE. This is why taking the space
        row first does not make two graph writers more likely to deadlock, or
        queue behind one another.
        """
        a_id = await _space("lk-ww-a")
        b_id = await _space("lk-ww-b")
        chunk_id = await _chunk(a_id)

        await scene.hold("SELECT id FROM memory_spaces WHERE id = %s FOR KEY SHARE", (a_id,))
        with caplog.at_level(logging.ERROR):
            await asyncio.wait_for(
                write_graph_for_chunk(chunk_id, a_id, [_ent("Widget")], []), timeout=5
            )

        _no_failure_logged(caplog)
        assert (
            await _count(
                "SELECT COUNT(*) AS n FROM entity_mentions WHERE chunk_id = %s", (chunk_id,)
            )
            == 1
        )


class TestMergeAndDeleteDoNotDeadlock:
    async def test_a_merge_of_two_leftovers_and_the_delete_that_removes_them(self, scene):
        """
        Merge locks winner and loser in id order. The delete's cascade visits
        them in table order, which is the opposite here. Both entities are
        leftovers, the one case where a delete can go through while a merge is
        running. With the space row taken first, the merge finishes before the
        delete counts, and then the delete removes what the merge left.
        """
        a_id = await _space("lk-mg-a")
        await _entity(a_id, "Zed", HIGH)  # first in the table
        await _entity(a_id, "Abe", LOW)

        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (LOW,))

        merger = scene.start(merge_entities(LOW, HIGH))
        await _wait_until_blocked(scene, 1)
        deleter = scene.start(delete_space("lk-mg-a"))
        await _wait_until_blocked(scene, 2)
        await scene.release()

        outcome = await _run_all(merger, deleter)

        assert isinstance(outcome[0], dict), f"merge: {outcome[0]!r}"
        assert outcome[1] is None, f"delete: {outcome[1]!r}"
        assert not await _space_exists("lk-mg-a")
        assert await _count("SELECT COUNT(*) AS n FROM entities WHERE space_id = %s", (a_id,)) == 0


class TestAnUncommittedPurgeIsStillCounted:
    """
    A purge deletes chunks, and their mentions with them. Until it commits, the
    mentions are still visible to the delete's count, so the entities they
    point at are in use and the delete is refused instead of cascading. This
    pins that one fact; the argument that the purge and `move_chunk` take no
    entity locks is in their docstrings and comments, not tested here.
    """

    async def test_the_in_use_count_still_sees_a_mention_whose_deletion_is_not_committed(
        self, scene
    ):
        a_id = await _space("lk-pg-a")
        b_id = await _space("lk-pg-b")
        entity_id = await _entity(a_id, "Widget")
        chunk_id = await _chunk(b_id)
        await execute_query(
            "INSERT INTO entity_mentions (entity_id, chunk_id, start_offset, end_offset) "
            "VALUES (%s, %s, 0, 6)",
            (entity_id, chunk_id),
        )

        await scene.hold("DELETE FROM chunks WHERE id = %s", (chunk_id,))
        with pytest.raises(SpaceNotEmpty):
            await asyncio.wait_for(delete_space("lk-pg-a"), timeout=5)

        assert await _space_exists("lk-pg-a")
        assert await fetch_one("SELECT id FROM entities WHERE id = %s", (entity_id,)) is not None


_PROBE_ROLE = "lk_probe_app"


async def _role_ddl(*statements: str) -> None:
    from memory_vault.models.db import get_pool

    pool = await get_pool()
    async with pool.connection() as conn:
        for stmt in statements:
            await conn.execute(stmt)  # nosec B608
        await conn.commit()


async def _drop_probe_role() -> None:
    row = await fetch_one("SELECT 1 AS x FROM pg_roles WHERE rolname = %s", (_PROBE_ROLE,))
    if row is not None:
        await _role_ddl(
            f'REASSIGN OWNED BY "{_PROBE_ROLE}" TO {settings.db_user}',
            f'DROP OWNED BY "{_PROBE_ROLE}"',
            f'DROP ROLE "{_PROBE_ROLE}"',
        )


@pytest_asyncio.fixture
async def app_role():
    """A login role holding only `memory_vault_app`, with a password made for this run.

    Roles belong to the whole database server, so the role is dropped in the
    teardown whatever happened, including a failure half way through creating it.
    """
    password = secrets.token_hex(16)
    try:
        await _drop_probe_role()
        await _role_ddl(
            f"CREATE ROLE \"{_PROBE_ROLE}\" LOGIN PASSWORD '{password}'",  # nosec B608
            f'GRANT "memory_vault_app" TO "{_PROBE_ROLE}"',
        )
        yield _PROBE_ROLE, password
    finally:
        await _drop_probe_role()


class TestTheWriterRunsAsTheApplicationRole:
    """
    The runtime role from migration 009 can SELECT, INSERT, UPDATE and DELETE
    but not change the schema. The new first statement of a graph write,
    `SELECT ... FOR KEY SHARE`, is a locking read, and a failure there would be
    swallowed and leave memories without graph links. So the real writer runs
    here on a pool that connects as a login role holding only
    `memory_vault_app`.
    """

    async def test_the_graph_rows_are_written(self, app_role, caplog):
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool

        from memory_vault.models import db

        role, password = app_role

        a_id = await _space("lk-role-a")
        b_id = await _space("lk-role-b")
        chunk_id = await _chunk(a_id)

        conninfo = psycopg.conninfo.make_conninfo(
            settings.database_url, user=role, password=password
        )
        role_pool = AsyncConnectionPool(
            conninfo=conninfo,
            min_size=1,
            max_size=2,
            open=False,
            kwargs={"row_factory": dict_row, "autocommit": False},
        )
        await role_pool.open()
        real_pool = db._pool
        try:
            async with role_pool.connection() as conn:
                cur = await conn.execute("SELECT current_user AS u")
                assert (await cur.fetchone())["u"] == role, "precondition: connected as the role"

            db._pool = role_pool
            entities = [_ent("Alpha"), _ent("Beta", 10)]
            relationships = [Relationship("Alpha", "Beta", "related_to")]
            with caplog.at_level(logging.WARNING):
                await write_graph_for_chunk(chunk_id, a_id, entities, relationships)
        finally:
            db._pool = real_pool
            await role_pool.close()

        _no_failure_logged(caplog)
        assert await _count("SELECT COUNT(*) AS n FROM entities WHERE space_id = %s", (a_id,)) == 2
        assert (
            await _count(
                "SELECT COUNT(*) AS n FROM entity_mentions WHERE chunk_id = %s", (chunk_id,)
            )
            == 2
        )
        assert (
            await _count("SELECT COUNT(*) AS n FROM relationships WHERE chunk_id = %s", (chunk_id,))
            == 1
        )

"""
A purge also removes the graph entities that no memory uses any more.

Entity names come out of a memory's text, so a purge that keeps them keeps part
of what it was asked to delete. An entity is in use, as `delete_space` counts
it, when a mention or a relationship still points at it, from any memory in any
space and forgotten or not.

The second half covers the sessions a purge can meet. It deletes entity rows,
and a graph write, a move, a merge, a space delete and another purge all lock
rows the purge needs. Those tests are driven by locks, never by sleeps: a helper
session holds one row to stop a real code path part-way, the test waits until
Postgres reports the paths as blocked, and only then is the row released.
"""

from __future__ import annotations

import asyncio

import psycopg
import pytest
import pytest_asyncio

from memory_vault.extraction.graph_writer import write_graph_for_chunk
from memory_vault.extraction.spacy_extractor import Relationship
from memory_vault.models.db import execute_query, fetch_one
from memory_vault.services import maintenance
from memory_vault.services.graph import merge_entities
from memory_vault.services.maintenance import purge_forgotten_memories
from memory_vault.services.spaces import (
    _ENTITIES_IN_USE_SQL,
    ChunkNotFound,
    delete_space,
    move_chunk,
)
from tests.test_graph_lock_order import (
    HIGH,
    LOW,
    TIMEOUT,
    _count,
    _ent,
    _entity,
    _no_failure_logged,
    _run_all,
    _Scene,
    _space,
    _space_exists,
    _wait_until_blocked,
)


@pytest_asyncio.fixture
async def scene():
    s = _Scene()
    yield s
    await s.close()


async def _memory(space_id: int, text: str) -> str:
    row = await fetch_one(
        "INSERT INTO chunks (space_id, content, chunk_index) VALUES (%s, %s, 0) RETURNING id",
        (space_id, text),
    )
    return str(row["id"])


async def _forget(chunk_id: str, days_ago: int = 1) -> None:
    await execute_query(
        """UPDATE chunks
           SET metadata = metadata || jsonb_build_object(
               'forgotten', true,
               'forgotten_at', (now() - make_interval(days => %s))::text)
           WHERE id = %s""",
        (days_ago, chunk_id),
    )


async def _names_in(space_id: int) -> set[str]:
    rows = await _all("SELECT name FROM entities WHERE space_id = %s", (space_id,))
    return {r["name"] for r in rows}


async def _all(sql: str, params: tuple = ()) -> list[dict]:
    from memory_vault.models.db import fetch_all

    return await fetch_all(sql, params)


async def _mention(entity_id: str, chunk_id: str) -> None:
    await execute_query(
        "INSERT INTO entity_mentions (entity_id, chunk_id, start_offset, end_offset) "
        "VALUES (%s, %s, 0, 1)",
        (entity_id, chunk_id),
    )


async def _a_memory_that_names(space_id: int, text: str, *names: str) -> str:
    chunk_id = await _memory(space_id, text)
    entities = [_ent(name, i * 10) for i, name in enumerate(names)]
    relationships = [Relationship(names[0], names[1], "related_to")] if len(names) > 1 else []
    await write_graph_for_chunk(chunk_id, space_id, entities, relationships)
    return chunk_id


class TestThePurgeRemovesNamesNothingUsesAnyMore:
    async def test_the_names_of_a_forgotten_and_purged_memory_are_gone(self):
        space = await _space("pe-basic")
        gone = await _a_memory_that_names(space, "Alice met Bob", "Alice Ng", "Bob Okafor")
        assert await _names_in(space) == {"Alice Ng", "Bob Okafor"}
        await _forget(gone)

        result = await purge_forgotten_memories(0)

        assert result["purged"] == 1
        assert await _names_in(space) == set()
        assert await _count("SELECT COUNT(*) AS n FROM relationships") == 0

    async def test_a_name_another_memory_still_mentions_stays(self):
        space = await _space("pe-mention")
        gone = await _a_memory_that_names(space, "Alice met Bob", "Alice Ng", "Bob Okafor")
        await _a_memory_that_names(space, "Alice alone", "Alice Ng")
        await _forget(gone)

        await purge_forgotten_memories(0)

        assert await _names_in(space) == {"Alice Ng"}

    async def test_a_name_another_memory_only_links_to_stays(self):
        space = await _space("pe-link")
        gone = await _a_memory_that_names(space, "Alice met Bob", "Alice Ng", "Bob Okafor")
        keeper = await _memory(space, "Carol knew Bob")
        carol = await _entity(space, "Carol Diaz")
        bob = (await fetch_one("SELECT id FROM entities WHERE name = 'Bob Okafor'"))["id"]
        await execute_query(
            "INSERT INTO relationships (source_entity_id, target_entity_id, type, chunk_id) "
            "VALUES (%s, %s, 'related_to', %s)",
            (carol, bob, keeper),
        )
        await _forget(gone)

        await purge_forgotten_memories(0)

        assert await _names_in(space) == {"Bob Okafor", "Carol Diaz"}

    async def test_a_name_a_forgotten_memory_that_is_not_old_enough_mentions_stays(self):
        space = await _space("pe-young")
        old = await _a_memory_that_names(space, "Alice here", "Alice Ng")
        young = await _a_memory_that_names(space, "Alice there", "Alice Ng")
        await _forget(old, days_ago=40)
        await _forget(young, days_ago=1)

        result = await purge_forgotten_memories(30)

        assert result["purged"] == 1
        assert result["remaining"] == 1
        assert await _names_in(space) == {"Alice Ng"}

    async def test_a_name_a_memory_in_another_space_mentions_stays(self):
        space = await _space("pe-cross-a")
        other = await _space("pe-cross-b")
        gone = await _a_memory_that_names(space, "Alice here", "Alice Ng")
        elsewhere = await _memory(other, "Mentions the other space's entity")
        alice = (await fetch_one("SELECT id FROM entities WHERE name = 'Alice Ng'"))["id"]
        await _mention(alice, elsewhere)
        await _forget(gone)

        await purge_forgotten_memories(0)

        assert await _names_in(space) == {"Alice Ng"}

    async def test_a_space_with_nothing_purged_is_left_alone(self):
        space = await _space("pe-touched")
        untouched = await _space("pe-untouched")
        gone = await _a_memory_that_names(space, "Alice here", "Alice Ng")
        await _entity(untouched, "Left Over")
        await _forget(gone)

        await purge_forgotten_memories(0)

        assert await _names_in(untouched) == {"Left Over"}

    async def test_what_stays_is_what_a_space_delete_counts_as_in_use(self):
        space = await _space("pe-rule")
        other = await _space("pe-rule-other")
        gone = await _a_memory_that_names(space, "Alice met Bob", "Alice Ng", "Bob Okafor")
        await _a_memory_that_names(space, "Bob and Carol", "Bob Okafor", "Carol Diaz")
        await _a_memory_that_names(other, "Dan alone", "Dan Voss")
        await _forget(gone)

        await purge_forgotten_memories(0)

        for space_id in (space, other):
            in_use = await _count(_ENTITIES_IN_USE_SQL, (space_id,))
            held = await _count(
                "SELECT COUNT(*) AS n FROM entities WHERE space_id = %s", (space_id,)
            )
            assert held == in_use, f"space {space_id} holds {held} entities, {in_use} in use"

    async def test_the_search_history_stays(self):
        space = await _space("pe-history")
        gone = await _a_memory_that_names(space, "Alice here", "Alice Ng")
        await execute_query(
            "INSERT INTO query_log (query_text, result_count) VALUES ('Alice Ng', 1)",
            commit=True,
        )
        await _forget(gone)

        await purge_forgotten_memories(0)

        assert (
            await _count("SELECT COUNT(*) AS n FROM query_log WHERE query_text = 'Alice Ng'") == 1
        )

    async def test_the_counts_keep_their_meaning(self):
        space = await _space("pe-counts")
        a = await _a_memory_that_names(space, "Alice here", "Alice Ng")
        b = await _a_memory_that_names(space, "Bob here", "Bob Okafor")
        c = await _memory(space, "Forgotten but young")
        d = await _memory(space, "Not forgotten")
        await _forget(a, 40)
        await _forget(b, 40)
        await _forget(c, 1)

        result = await purge_forgotten_memories(30)

        assert result == {"purged": 2, "remaining": 1}
        assert await _names_in(space) == set()
        assert await _count("SELECT COUNT(*) AS n FROM chunks WHERE id = %s", (d,)) == 1

    async def test_nothing_to_purge_removes_nothing(self):
        space = await _space("pe-nothing")
        await _entity(space, "Left Over")

        result = await purge_forgotten_memories(0)

        assert result == {"purged": 0, "remaining": 0}
        assert await _names_in(space) == {"Left Over"}

    async def test_the_scheduler_and_the_command_report_the_same_counts(self, capsys):
        from memory_vault.cli import _cmd_purge_forgotten
        from memory_vault.scheduler.operations import run_purge_forgotten

        space = await _space("pe-same")
        one = await _a_memory_that_names(space, "Alice here", "Alice Ng")
        two = await _a_memory_that_names(space, "Bob here", "Bob Okafor")
        await _forget(one, 40)
        await _forget(two, 40)

        scheduled = await run_purge_forgotten({"older_than_days": 30})

        assert scheduled == {
            "success": True,
            "purged": 2,
            "remaining": 0,
            "older_than_days": 30,
        }
        assert await _names_in(space) == set()

        three = await _a_memory_that_names(space, "Carol here", "Carol Diaz")
        await _forget(three, 40)

        import memory_vault.models.db as db

        # The command opens and closes the pool itself; the suite's pool stays.
        async def keep(*_a, **_k):
            return None

        real_init, real_close = db.init_pool, db.close_pool
        db.init_pool, db.close_pool = keep, keep
        try:
            await _cmd_purge_forgotten(30)
        finally:
            db.init_pool, db.close_pool = real_init, real_close

        out = capsys.readouterr().out
        assert "Purged 1 memory(ies)" in out
        assert "0 forgotten memory(ies) remain" in out
        assert not await _names_in(space), "the command removes the names as the scheduler does"


class TestAPurgeAndAGraphWrite:
    async def test_an_entity_a_write_is_about_to_use_is_not_deleted(self, scene, caplog):
        space = await _space("pl-write-first")
        old = await _memory(space, "an old memory")
        await _forget(old)
        low = await _entity(space, "Aaa Entity", LOW)
        await _entity(space, "Bbb Entity", HIGH)
        fresh = await _memory(space, "a new memory")
        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (HIGH,))

        # The write locks Aaa and then waits for Bbb, which the helper holds.
        writer = scene.start(
            write_graph_for_chunk(fresh, space, [_ent("Aaa Entity"), _ent("Bbb Entity", 20)], [])
        )
        await _wait_until_blocked(scene, 1)
        purge = scene.start(purge_forgotten_memories(0))
        await _wait_until_blocked(scene, 2)

        await scene.release()
        await asyncio.wait_for(asyncio.gather(writer, purge), timeout=TIMEOUT)

        assert await _names_in(space) == {"Aaa Entity", "Bbb Entity"}
        assert (
            await _count("SELECT COUNT(*) AS n FROM entity_mentions WHERE chunk_id = %s", (fresh,))
            == 2
        )
        assert await _count("SELECT COUNT(*) AS n FROM entities WHERE id = %s", (low,)) == 1
        assert await _count("SELECT COUNT(*) AS n FROM chunks WHERE id = %s", (old,)) == 0
        _no_failure_logged(caplog)

    async def test_a_write_that_comes_after_the_purge_has_locked_an_entity_makes_it_anew(
        self, scene, caplog
    ):
        space = await _space("pl-purge-first")
        old = await _memory(space, "an old memory")
        await _forget(old)
        await _entity(space, "Aaa Entity", LOW)
        await _entity(space, "Bbb Entity", HIGH)
        fresh = await _memory(space, "a new memory")
        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (HIGH,))

        # The purge locks Aaa and waits for Bbb; the write waits for Aaa.
        purge = scene.start(purge_forgotten_memories(0))
        await _wait_until_blocked(scene, 1)
        writer = scene.start(write_graph_for_chunk(fresh, space, [_ent("Aaa Entity")], []))
        await _wait_until_blocked(scene, 2)

        await scene.release()
        await asyncio.wait_for(asyncio.gather(purge, writer), timeout=TIMEOUT)

        assert await _names_in(space) == {"Aaa Entity"}
        assert (
            await _count("SELECT COUNT(*) AS n FROM entity_mentions WHERE chunk_id = %s", (fresh,))
            == 1
        )
        _no_failure_logged(caplog)


class TestAPurgeAndAMove:
    @pytest.fixture(autouse=True)
    def _no_extraction(self, monkeypatch):
        from memory_vault.services import ingestion

        async def nothing(*_a, **_k):
            return None

        monkeypatch.setattr(ingestion, "_run_extraction", nothing)

    async def test_a_memory_that_moves_first_is_not_purged(self, scene):
        space = await _space("pm-move-first")
        target = await _space("pm-move-first-target")
        chunk = await _a_memory_that_names(space, "Alice here", "Alice Ng")
        await _forget(chunk)
        await scene.hold("SELECT id FROM memory_spaces WHERE id = %s FOR UPDATE", (target,))

        mover = scene.start(move_chunk(chunk, "pm-move-first-target"))
        await _wait_until_blocked(scene, 1)
        purge = scene.start(purge_forgotten_memories(0))
        await _wait_until_blocked(scene, 2)

        await scene.release()
        moved, purged = await asyncio.wait_for(asyncio.gather(mover, purge), timeout=TIMEOUT)

        assert moved["moved"] is True
        assert purged["purged"] == 0
        row = await fetch_one("SELECT space_id FROM chunks WHERE id = %s", (chunk,))
        assert row is not None and int(row["space_id"]) == target

    async def test_a_memory_that_is_purged_first_cannot_be_moved_after(self, scene):
        space = await _space("pm-purge-first")
        await _space("pm-purge-first-target")
        chunk = await _a_memory_that_names(space, "Alice here", "Alice Ng")
        await _forget(chunk)
        alice = (await fetch_one("SELECT id FROM entities WHERE name = 'Alice Ng'"))["id"]
        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (alice,))

        purge = scene.start(purge_forgotten_memories(0))
        await _wait_until_blocked(scene, 1)
        mover = scene.start(move_chunk(chunk, "pm-purge-first-target"))
        await _wait_until_blocked(scene, 2)

        await scene.release()
        purged, moved = await _run_all(purge, mover)

        assert purged["purged"] == 1
        assert isinstance(moved, ChunkNotFound), moved
        assert await _names_in(space) == set()


class TestAPurgeAndAMerge:
    async def test_both_finish_and_nothing_is_left_unused(self, scene):
        space = await _space("pg-merge")
        old = await _memory(space, "an old memory")
        await _forget(old)
        await _entity(space, "Aaa Entity", LOW)
        await _entity(space, "Bbb Entity", HIGH)
        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (HIGH,))

        merge = scene.start(merge_entities(HIGH, LOW))
        await _wait_until_blocked(scene, 1)
        purge = scene.start(purge_forgotten_memories(0))
        await _wait_until_blocked(scene, 2)

        await scene.release()
        merged, purged = await _run_all(merge, purge)

        assert not isinstance(merged, BaseException), merged
        assert not isinstance(purged, BaseException), purged
        assert purged["purged"] == 1
        assert await _names_in(space) == set()


class TestAPurgeAndASpaceDelete:
    async def test_a_delete_started_while_the_purge_runs_waits_and_then_finds_the_space_empty(
        self, scene
    ):
        space = await _space("ps-delete-waits")
        chunk = await _a_memory_that_names(space, "Alice here", "Alice Ng")
        await _forget(chunk)
        alice = (await fetch_one("SELECT id FROM entities WHERE name = 'Alice Ng'"))["id"]
        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (alice,))

        purge = scene.start(purge_forgotten_memories(0))
        await _wait_until_blocked(scene, 1)
        deleter = scene.start(delete_space("ps-delete-waits"))
        await _wait_until_blocked(scene, 2)

        await scene.release()
        purged, deleted = await _run_all(purge, deleter)

        assert purged["purged"] == 1
        assert deleted is None, deleted
        assert not await _space_exists("ps-delete-waits")

    async def test_a_purge_waits_for_a_delete_that_holds_the_space(self, scene):
        space = await _space("ps-purge-waits")
        chunk = await _a_memory_that_names(space, "Alice here", "Alice Ng")
        await _forget(chunk)
        await scene.hold("SELECT id FROM memory_spaces WHERE id = %s FOR UPDATE", (space,))

        purge = scene.start(purge_forgotten_memories(0))
        await _wait_until_blocked(scene, 1)

        await scene.release()
        purged = await asyncio.wait_for(purge, timeout=TIMEOUT)

        assert purged["purged"] == 1
        assert await _names_in(space) == set()


class TestTwoPurges:
    async def test_two_purges_at_the_same_moment_each_memory_once(self, scene):
        space = await _space("pp-two")
        chunk = await _a_memory_that_names(space, "Alice met Bob", "Alice Ng", "Bob Okafor")
        await _forget(chunk)
        alice = (await fetch_one("SELECT id FROM entities WHERE name = 'Alice Ng'"))["id"]
        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (alice,))

        first = scene.start(purge_forgotten_memories(0))
        await _wait_until_blocked(scene, 1)
        second = scene.start(purge_forgotten_memories(0))
        await _wait_until_blocked(scene, 2)

        await scene.release()
        a, b = await _run_all(first, second)

        assert not isinstance(a, BaseException), a
        assert not isinstance(b, BaseException), b
        assert a["purged"] + b["purged"] == 1
        assert await _names_in(space) == set()


class TestADeadlockIsTriedAgain:
    async def test_a_deadlock_ends_the_purge_try_and_it_runs_again(self, monkeypatch):
        calls = {"n": 0}
        real = maintenance._purge_once

        async def flaky(older_than_days):
            calls["n"] += 1
            if calls["n"] < 3:
                raise psycopg.errors.DeadlockDetected("deadlock detected")
            return await real(older_than_days)

        monkeypatch.setattr(maintenance, "_purge_once", flaky)
        monkeypatch.setattr(maintenance, "_backoff", _no_wait)
        space = await _space("pr-retry")
        chunk = await _a_memory_that_names(space, "Alice here", "Alice Ng")
        await _forget(chunk)

        result = await purge_forgotten_memories(0)

        assert calls["n"] == 3
        assert result["purged"] == 1

    async def test_after_three_tries_the_failure_is_reported(self, monkeypatch):
        calls = {"n": 0}

        async def always(_older_than_days):
            calls["n"] += 1
            raise psycopg.errors.DeadlockDetected("deadlock detected")

        monkeypatch.setattr(maintenance, "_purge_once", always)
        monkeypatch.setattr(maintenance, "_backoff", _no_wait)

        with pytest.raises(psycopg.errors.DeadlockDetected):
            await purge_forgotten_memories(0)

        assert calls["n"] == 3

    async def test_another_error_is_not_tried_again(self, monkeypatch):
        calls = {"n": 0}

        async def broken(_older_than_days):
            calls["n"] += 1
            raise RuntimeError("not a deadlock")

        monkeypatch.setattr(maintenance, "_purge_once", broken)

        with pytest.raises(RuntimeError):
            await purge_forgotten_memories(0)

        assert calls["n"] == 1


async def _no_wait(_attempt: int) -> None:
    return None

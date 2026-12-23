"""
Graph writes, entity merges and purges in one space take turns.

Each of them takes the space row FOR NO KEY UPDATE before it touches any
entity. That mode conflicts with itself, so two of them in one space run one
after the other, and it does not conflict with the lock that storing a memory or
moving one takes on a space row (a foreign-key check). A space delete still
takes the row FOR UPDATE and still waits for all of them.

The first half pins the waiting itself. The second half drives the sessions into
the order the space lock keeps apart (a name that only exists after a write has
looked for it, met by a purge, a merge or another write) and checks that nobody
has to be tried again: the retries are switched off in those tests, so a
deadlock shows up as a failed write, a failed purge or a failed merge.

Writes and merges also queue inside the process (`test_graph_turns`). Where a
test here is about the database lock, one side calls the path below that queue
(`_write_once`, `_merge_in_one_transaction`) or is a purge, which runs in another
process and never uses it, so the two meet at the database as sessions of two
processes would.

All of it is driven by locks, never by sleeps, as in `test_graph_lock_order`.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
import pytest_asyncio

from memory_vault.extraction import graph_writer
from memory_vault.extraction.graph_writer import _write_once, write_graph_for_chunk
from memory_vault.models.db import execute_query
from memory_vault.services import maintenance
from memory_vault.services.graph import _merge_in_one_transaction, merge_entities
from memory_vault.services.maintenance import purge_forgotten_memories
from memory_vault.services.spaces import move_chunk
from tests.test_graph_data_integrity import _chunk_in, _mentions, _wait_for_lock_waiters
from tests.test_graph_lock_order import (
    HIGH,
    LOW,
    _count,
    _ent,
    _entity,
    _no_failure_logged,
    _run_all,
    _Scene,
    _space,
    _wait_until_blocked,
)
from tests.test_purge_entities import _forget, _memory, _names_in

QUICKLY = 5


@pytest_asyncio.fixture
async def scene():
    s = _Scene()
    yield s
    await s.close()


_HOLD_THE_SPACE = "SELECT id FROM memory_spaces WHERE id = %s FOR NO KEY UPDATE"


class _Pause:
    """Stops graph writes right after they have looked for existing entities.

    At that point a write holds the space row and its memory's row and has
    locked the entities that exist so far, which is the moment other sessions
    need to meet it at. `reached[n]` is set when the n-th write gets there and
    `go[n]` lets it on.
    """

    def __init__(self, monkeypatch, count: int) -> None:
        self.reached = [asyncio.Event() for _ in range(count)]
        self.go = [asyncio.Event() for _ in range(count)]
        self._calls = 0
        original = graph_writer._lock_existing_entities

        async def paused(conn, space_id, ordered):
            await original(conn, space_id, ordered)
            n = self._calls
            self._calls += 1
            if n < count:
                self.reached[n].set()
                await self.go[n].wait()

        monkeypatch.setattr(graph_writer, "_lock_existing_entities", paused)


async def _first_of(*awaitables) -> None:
    tasks = [asyncio.ensure_future(a) for a in awaitables]
    try:
        await asyncio.wait_for(asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED), 20)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class TestPathsInOneSpaceWaitForEachOther:
    async def test_a_graph_write_waits_while_another_path_holds_the_space(self, scene):
        space_id = await _space("tt-write")
        chunk_id = await _chunk_in(space_id)

        await scene.hold(_HOLD_THE_SPACE, (space_id,))
        writer = scene.start(write_graph_for_chunk(chunk_id, space_id, [_ent("Widget")], []))
        await _wait_until_blocked(scene, 1)
        await scene.release()
        await asyncio.wait_for(writer, 20)

        assert await _mentions(chunk_id) == 1

    async def test_a_merge_waits_while_another_path_holds_the_space(self, scene):
        space_id = await _space("tt-merge")
        await _entity(space_id, "Alpha", LOW)
        await _entity(space_id, "Beta", HIGH)

        await scene.hold(_HOLD_THE_SPACE, (space_id,))
        merger = scene.start(merge_entities(LOW, HIGH))
        await _wait_until_blocked(scene, 1)
        await scene.release()
        merged = await asyncio.wait_for(merger, 20)

        assert merged["winner_id"] == LOW

    async def test_a_purge_waits_while_another_path_holds_the_space(self, scene):
        space_id = await _space("tt-purge")
        old = await _memory(space_id, "an old memory")
        await _forget(old)

        await scene.hold(_HOLD_THE_SPACE, (space_id,))
        purge = scene.start(purge_forgotten_memories(0))
        await _wait_until_blocked(scene, 1)
        await scene.release()
        purged = await asyncio.wait_for(purge, 20)

        assert purged["purged"] == 1

    async def test_two_graph_writes_in_one_space_run_one_after_the_other(self, scene, monkeypatch):
        space_id = await _space("tt-two-writes")
        c1 = await _chunk_in(space_id, "one")
        c2 = await _chunk_in(space_id, "two")
        pause = _Pause(monkeypatch, 2)

        # `_write_once` skips the queue inside the process, so this tests the
        # database lock alone, which is what other processes meet.
        first = scene.start(_write_once(c1, space_id, [_ent("Alpha")], []))
        await asyncio.wait_for(pause.reached[0].wait(), 20)
        second = scene.start(_write_once(c2, space_id, [_ent("Alpha")], []))
        await _wait_for_lock_waiters(1)
        assert not pause.reached[1].is_set(), (
            "the second write went on while the first held the space"
        )

        pause.go[0].set()
        pause.go[1].set()
        await _run_all(first, second)

        assert (await _mentions(c1), await _mentions(c2)) == (1, 1)


class TestWorkInOtherPlacesDoesNotWait:
    async def test_writes_merges_and_purges_in_another_space_do_not_wait(self, scene):
        busy = await _space("tt-other-busy")
        free = await _space("tt-other-free")
        chunk_id = await _chunk_in(free)
        await _entity(free, "Alpha", LOW)
        await _entity(free, "Beta", HIGH)
        old = await _memory(free, "an old memory")
        await _forget(old)

        await scene.hold(_HOLD_THE_SPACE, (busy,))

        await asyncio.wait_for(
            write_graph_for_chunk(chunk_id, free, [_ent("Gamma")], []), timeout=QUICKLY
        )
        merged = await asyncio.wait_for(merge_entities(LOW, HIGH), timeout=QUICKLY)
        purged = await asyncio.wait_for(purge_forgotten_memories(0), timeout=QUICKLY)

        assert await _mentions(chunk_id) == 1
        assert merged["winner_id"] == LOW
        assert purged["purged"] == 1

    async def test_storing_a_memory_does_not_wait_while_a_write_holds_the_space(
        self, scene, monkeypatch
    ):
        space_id = await _space("tt-store")
        chunk_id = await _chunk_in(space_id)
        pause = _Pause(monkeypatch, 1)

        writer = scene.start(write_graph_for_chunk(chunk_id, space_id, [_ent("Widget")], []))
        await asyncio.wait_for(pause.reached[0].wait(), 20)

        stored = await asyncio.wait_for(_chunk_in(space_id, "another memory"), timeout=QUICKLY)

        pause.go[0].set()
        await _run_all(writer)
        assert stored is not None
        assert await _mentions(chunk_id) == 1

    async def test_moving_a_memory_into_the_space_does_not_wait_while_a_write_holds_it(
        self, scene, monkeypatch
    ):
        from memory_vault.services import ingestion

        async def no_extraction(*_args, **_kwargs):
            return None

        monkeypatch.setattr(ingestion, "_run_extraction", no_extraction)
        target = await _space("tt-move-in")
        source = await _space("tt-move-from")
        writer_chunk = await _chunk_in(target)
        moving = await _chunk_in(source, "a memory that moves")
        pause = _Pause(monkeypatch, 1)

        writer = scene.start(write_graph_for_chunk(writer_chunk, target, [_ent("Widget")], []))
        await asyncio.wait_for(pause.reached[0].wait(), 20)

        moved = await asyncio.wait_for(move_chunk(moving, "tt-move-in"), timeout=QUICKLY)

        pause.go[0].set()
        await _run_all(writer)
        assert moved["moved"] is True


class TestNobodyIsEndedByADeadlock:
    """
    A write looks for the entities that exist, and finds only some. Before the
    write goes on, another session creates an entity with a name that sorts
    before the one it found. The write then reaches that entity late, after it
    has locked one that sorts after it.
    """

    @pytest.fixture(autouse=True)
    def _no_second_try(self, monkeypatch):
        monkeypatch.setattr(graph_writer, "MAX_TRIES", 1)
        monkeypatch.setattr(maintenance, "MAX_TRIES", 1)

    async def test_two_writes_in_one_space_that_meet_at_an_entity_found_late(
        self, monkeypatch, caplog
    ):
        """
        The first write finds no existing entity. Another session commits
        Xray. The second write finds Xray and locks it, then goes on to insert
        Alpha, which sorts before it. The first inserts Alpha and waits for
        Xray, and the second waits for Alpha.
        """
        space_id = await _space("tt-late-writes")
        c1 = await _chunk_in(space_id, "one")
        c3 = await _chunk_in(space_id, "three")
        entities = [_ent("Alpha"), _ent("Xray", 10)]
        pause = _Pause(monkeypatch, 2)

        with caplog.at_level(logging.ERROR):
            # `_write_once` skips the queue inside the process: these two meet
            # at the database lock, as two processes would.
            w1 = asyncio.create_task(_write_once(c1, space_id, entities, []))
            await asyncio.wait_for(pause.reached[0].wait(), 20)
            await execute_query(
                "INSERT INTO entities (name, type, space_id) VALUES ('Xray', 'Tool', %s)",
                (space_id,),
                commit=True,
            )
            w3 = asyncio.create_task(_write_once(c3, space_id, entities, []))
            await _first_of(pause.reached[1].wait(), _wait_for_lock_waiters(1))
            if pause.reached[1].is_set():
                # Not taking turns: the second write got past its lookup and
                # holds Xray. Let the first one run into it.
                pause.go[0].set()
                await _wait_for_lock_waiters(1)
                pause.go[1].set()
            else:
                pause.go[0].set()
                pause.go[1].set()
            outcome = await asyncio.wait_for(asyncio.gather(w1, w3, return_exceptions=True), 60)

        assert outcome == [None, None], outcome
        _no_failure_logged(caplog)
        assert (await _mentions(c1), await _mentions(c3)) == (2, 2)

    async def test_a_write_and_a_purge_that_meet_at_an_entity_found_late(
        self, scene, monkeypatch, caplog
    ):
        """
        The write has locked Beta, which nothing uses yet. Another session then
        commits Alpha, whose id sorts before Beta's. The purge locks the
        entities nothing uses, Alpha first, and wants Beta, while the write goes
        on to Alpha.
        """
        space_id = await _space("tt-late-purge")
        old = await _memory(space_id, "an old memory")
        await _forget(old)
        await _entity(space_id, "Beta Entity", HIGH)
        fresh = await _chunk_in(space_id, "a fresh memory")
        pause = _Pause(monkeypatch, 1)
        entities = [_ent("Alpha Entity"), _ent("Beta Entity", 20)]

        with caplog.at_level(logging.ERROR):
            writer = scene.start(write_graph_for_chunk(fresh, space_id, entities, []))
            await asyncio.wait_for(pause.reached[0].wait(), 20)
            await _entity(space_id, "Alpha Entity", LOW)
            purge = scene.start(purge_forgotten_memories(0))
            await _wait_for_lock_waiters(1)
            pause.go[0].set()
            outcome = await _run_all(writer, purge)

        assert outcome[0] is None, f"write: {outcome[0]!r}"
        assert isinstance(outcome[1], dict), f"purge: {outcome[1]!r}"
        _no_failure_logged(caplog)
        assert await _names_in(space_id) == {"Alpha Entity", "Beta Entity"}
        assert await _mentions(fresh) == 2
        assert await _count("SELECT COUNT(*) AS n FROM chunks WHERE id = %s", (old,)) == 0

    async def test_a_write_and_a_merge_that_meet_at_an_entity_found_late(
        self, scene, monkeypatch, caplog
    ):
        """
        The same order with a merge of the late entity into the one the write
        holds: the merge locks both by id, the late one first.
        """
        space_id = await _space("tt-late-merge")
        await _entity(space_id, "Beta Entity", HIGH)
        fresh = await _chunk_in(space_id, "a fresh memory")
        pause = _Pause(monkeypatch, 1)
        entities = [_ent("Alpha Entity"), _ent("Beta Entity", 20)]

        with caplog.at_level(logging.ERROR):
            writer = scene.start(write_graph_for_chunk(fresh, space_id, entities, []))
            await asyncio.wait_for(pause.reached[0].wait(), 20)
            await _entity(space_id, "Alpha Entity", LOW)
            # The merge without the queue inside the process: it meets the
            # write at the database lock, as a merge in another process would.
            merger = scene.start(_merge_in_one_transaction(LOW, HIGH))
            await _wait_for_lock_waiters(1)
            pause.go[0].set()
            outcome = await _run_all(writer, merger)

        assert outcome[0] is None, f"write: {outcome[0]!r}"
        assert isinstance(outcome[1], dict), f"merge: {outcome[1]!r}"
        _no_failure_logged(caplog)
        assert await _names_in(space_id) == {"Alpha Entity"}
        assert await _mentions(fresh) == 2

"""
Graph writes and merges that wait for a space wait without holding a pool
connection.

When another session holds a space row, every graph write or merge for that
space has to wait for it. If each one waited at the database it would hold a
connection from the pool while it did, and with more of them than the pool has
connections every other request that needs the database would wait too: a
read, a search, storing a memory in another space. They queue inside the process
first, one per space, and only a few at a time may go on to the database.

The helper session here stands for any other holder of the row: another
process, such as the command line or the scheduler, is the real case. Each test
puts more waiting work in the space than the pool has connections and checks
that work for another space still answers promptly, and that every waiting
write has its links once the row is released.
"""

from __future__ import annotations

import asyncio

import pytest_asyncio
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from memory_vault.config import settings
from memory_vault.extraction.graph_writer import write_graph_for_chunk
from memory_vault.models import db
from memory_vault.models.db import fetch_one, get_pool
from memory_vault.services.graph import merge_entities
from tests.test_graph_data_integrity import _chunk_in, _mentions
from tests.test_graph_lock_order import _ent, _entity, _run_all, _Scene, _space, _wait_until_blocked

QUICKLY = 5


@pytest_asyncio.fixture
async def scene():
    s = _Scene()
    yield s
    await s.close()


@pytest_asyncio.fixture(autouse=True)
async def a_pool_of_its_own(monkeypatch):
    """Six connections, all open at the start, and so two slots for graph writes.

    The suite's pool is built in another event loop and cannot grow in this
    one, so it cannot show what a pool that is used up looks like.
    """
    pool = AsyncConnectionPool(
        conninfo=settings.database_url,
        min_size=6,
        max_size=6,
        open=False,
        kwargs={"row_factory": dict_row, "autocommit": False},
    )
    await pool.open(wait=True)
    monkeypatch.setattr(db, "_pool", pool)
    yield pool
    await pool.close()


async def _pool_size() -> int:
    return (await get_pool()).max_size


async def _let_the_others_ask_the_pool() -> None:
    # What must not happen is a negative: waiting work using up the pool. It
    # takes a moment for every task to reach the pool, so give them one.
    await asyncio.sleep(0.5)


async def _other_work_answers_promptly(other: int, graph_write: bool = True) -> None:
    """A read and a store in another space, and its graph write.

    The graph write is left out when the held spaces use up the slots: then it
    waits for one, which is the limit working, while the read and the store
    only need the pool.
    """
    row = await asyncio.wait_for(fetch_one("SELECT 1 AS n"), timeout=QUICKLY)
    assert row["n"] == 1
    stored = await asyncio.wait_for(_chunk_in(other, "stored while others wait"), timeout=QUICKLY)
    assert stored
    if graph_write:
        await asyncio.wait_for(
            write_graph_for_chunk(stored, other, [_ent("Elsewhere")], []), timeout=QUICKLY
        )
        assert await _mentions(stored) == 1


class TestWorkInOtherSpacesAnswersWhileManyWritesWait:
    async def test_more_writes_than_pool_connections_wait_in_one_space(self, scene):
        busy = await _space("wc-one-busy")
        other = await _space("wc-one-other")
        count = await _pool_size() + 5
        chunks = [await _chunk_in(busy, f"memory {i}") for i in range(count)]

        await scene.hold("SELECT id FROM memory_spaces WHERE id = %s FOR NO KEY UPDATE", (busy,))
        writers = [
            scene.start(write_graph_for_chunk(c, busy, [_ent("Alpha"), _ent("Beta", 10)], []))
            for c in chunks
        ]
        await _wait_until_blocked(scene, 1)
        await _let_the_others_ask_the_pool()

        await _other_work_answers_promptly(other)

        await scene.release()
        outcome = await _run_all(*writers)
        assert all(o is None for o in outcome), outcome
        assert [await _mentions(c) for c in chunks] == [2] * count

    async def test_the_rows_of_several_spaces_held_at_once(self, scene):
        spaces = [await _space(f"wc-many-{i}") for i in range(4)]
        other = await _space("wc-many-other")
        per_space = await _pool_size()
        chunks = {
            s: [await _chunk_in(s, f"memory {s} {i}") for i in range(per_space)] for s in spaces
        }

        await scene.hold(
            "SELECT id FROM memory_spaces WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE",
            (spaces,),
        )
        writers = [
            scene.start(write_graph_for_chunk(c, s, [_ent("Alpha")], []))
            for s in spaces
            for c in chunks[s]
        ]
        await _wait_until_blocked(scene, 1)
        await _let_the_others_ask_the_pool()

        await _other_work_answers_promptly(other, graph_write=False)

        await scene.release()
        outcome = await _run_all(*writers)
        assert all(o is None for o in outcome), outcome
        for s in spaces:
            assert [await _mentions(c) for c in chunks[s]] == [1] * per_space

    async def test_merges_wait_in_the_process_too(self, scene):
        busy = await _space("wc-merge-busy")
        other = await _space("wc-merge-other")
        size = await _pool_size()
        pairs = [
            (await _entity(busy, f"Winner {i}"), await _entity(busy, f"Loser {i}"))
            for i in range(size + 3)
        ]
        chunks = [await _chunk_in(busy, f"memory {i}") for i in range(size + 3)]

        await scene.hold("SELECT id FROM memory_spaces WHERE id = %s FOR NO KEY UPDATE", (busy,))
        merges = [scene.start(merge_entities(w, loser)) for w, loser in pairs]
        writers = [scene.start(write_graph_for_chunk(c, busy, [_ent("Alpha")], [])) for c in chunks]
        await _wait_until_blocked(scene, 1)
        await _let_the_others_ask_the_pool()

        await _other_work_answers_promptly(other)

        await scene.release()
        outcome = await _run_all(*merges, *writers)
        assert all(not isinstance(o, BaseException) for o in outcome), outcome
        assert [await _mentions(c) for c in chunks] == [1] * len(chunks)
        left = await fetch_one("SELECT COUNT(*) AS n FROM entities WHERE name LIKE 'Loser %'")
        assert left["n"] == 0


class TestACancelledWaitingWriteLeavesNothingTaken:
    async def test_the_others_go_on_and_the_space_is_free_afterwards(self, scene):
        space = await _space("wc-cancel")
        chunks = [await _chunk_in(space, f"memory {i}") for i in range(3)]

        await scene.hold("SELECT id FROM memory_spaces WHERE id = %s FOR NO KEY UPDATE", (space,))
        first = scene.start(write_graph_for_chunk(chunks[0], space, [_ent("Alpha")], []))
        await _wait_until_blocked(scene, 1)
        second = scene.start(write_graph_for_chunk(chunks[1], space, [_ent("Alpha")], []))
        third = scene.start(write_graph_for_chunk(chunks[2], space, [_ent("Alpha")], []))
        await _let_the_others_ask_the_pool()

        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        await scene.release()
        await _run_all(first, third)

        assert second.cancelled()
        assert (await _mentions(chunks[0]), await _mentions(chunks[1])) == (1, 0)
        assert await _mentions(chunks[2]) == 1
        later = await _chunk_in(space, "a later memory")
        await asyncio.wait_for(
            write_graph_for_chunk(later, space, [_ent("Alpha")], []), timeout=QUICKLY
        )
        assert await _mentions(later) == 1

"""
The in-process queue that graph writes and merges wait in before they take a
pool connection (`services/graph_turns.py`).

One at a time per space, a few at a time over all spaces, nothing left behind by
a waiter that is cancelled, and no table entry for a space that nobody waits for.
"""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from memory_vault.models.db import get_pool
from memory_vault.services.graph_turns import graph_turn, slots_for, waiting_spaces


async def _enter(space_id: int, log: list, name: str, release: asyncio.Event) -> None:
    async with graph_turn(space_id):
        log.append(("in", name))
        await release.wait()
        log.append(("out", name))


async def _until(predicate) -> None:
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it never happened")


@pytest_asyncio.fixture
async def two_slots():
    """Slots for the loop of the test: the suite's pool would give only one."""
    from memory_vault.services import graph_turns

    loop = asyncio.get_running_loop()
    graph_turns._by_loop[loop] = graph_turns._Turns(2)
    yield
    graph_turns._by_loop.pop(loop, None)


class TestTheNumberOfSlots:
    @pytest.mark.parametrize(("pool_size", "slots"), [(1, 1), (2, 1), (5, 1), (10, 3), (30, 10)])
    def test_a_third_of_the_pool_and_at_least_one(self, pool_size, slots):
        assert slots_for(pool_size) == slots

    async def test_it_follows_the_pool_that_is_open(self):
        assert slots_for((await get_pool()).max_size) >= 1


class TestOneAtATimePerSpace:
    async def test_the_second_waits_for_the_first_in_the_same_space(self):
        log: list = []
        first_go, second_go = asyncio.Event(), asyncio.Event()
        first = asyncio.create_task(_enter(1, log, "first", first_go))
        await _until(lambda: ("in", "first") in log)
        second = asyncio.create_task(_enter(1, log, "second", second_go))
        await asyncio.sleep(0.05)
        assert ("in", "second") not in log

        first_go.set()
        await _until(lambda: ("in", "second") in log)
        second_go.set()
        await asyncio.gather(first, second)
        assert log == [("in", "first"), ("out", "first"), ("in", "second"), ("out", "second")]

    async def test_the_waiting_one_holds_no_slot(self, two_slots):
        """
        Two slots. The first write holds one and the space; the second waits for
        the space. If it held the other slot while it waited, a write for a
        different space could not start. It starts at once.
        """
        log: list = []
        a_go, a2_go, b_go = asyncio.Event(), asyncio.Event(), asyncio.Event()
        a = asyncio.create_task(_enter(1, log, "a", a_go))
        await _until(lambda: ("in", "a") in log)
        a2 = asyncio.create_task(_enter(1, log, "a2", a2_go))  # waits for the space
        await asyncio.sleep(0.05)
        b = asyncio.create_task(_enter(2, log, "b", b_go))  # another space
        await _until(lambda: ("in", "b") in log)
        assert ("in", "a2") not in log

        a_go.set()
        await _until(lambda: ("in", "a2") in log)
        a2_go.set()
        b_go.set()
        await asyncio.gather(a, a2, b)


class TestFewAtATimeOverAllSpaces:
    async def test_with_one_slot_a_second_space_waits_for_the_first(self):
        pool = await get_pool()
        assert slots_for(pool.max_size) == 1, "this test needs a pool that gives one slot"
        log: list = []
        a_go, b_go = asyncio.Event(), asyncio.Event()
        a = asyncio.create_task(_enter(1, log, "a", a_go))
        await _until(lambda: ("in", "a") in log)
        b = asyncio.create_task(_enter(2, log, "b", b_go))
        await asyncio.sleep(0.05)
        assert ("in", "b") not in log

        a_go.set()
        await _until(lambda: ("in", "b") in log)
        b_go.set()
        await asyncio.gather(a, b)


class TestCancellation:
    async def test_a_cancelled_waiter_leaves_nothing_taken(self):
        log: list = []
        first_go, third_go = asyncio.Event(), asyncio.Event()
        first = asyncio.create_task(_enter(1, log, "first", first_go))
        await _until(lambda: ("in", "first") in log)
        second = asyncio.create_task(_enter(1, log, "second", asyncio.Event()))
        third = asyncio.create_task(_enter(1, log, "third", third_go))
        await asyncio.sleep(0.05)

        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        first_go.set()
        await _until(lambda: ("in", "third") in log)
        third_go.set()
        await asyncio.gather(first, third)

        assert ("in", "second") not in log
        assert await waiting_spaces() == 0

    async def test_a_waiter_cancelled_for_the_slot_gives_back_its_space(self):
        pool = await get_pool()
        assert slots_for(pool.max_size) == 1, "this test needs a pool that gives one slot"
        log: list = []
        a_go, c_go = asyncio.Event(), asyncio.Event()
        a = asyncio.create_task(_enter(1, log, "a", a_go))
        await _until(lambda: ("in", "a") in log)
        b = asyncio.create_task(
            _enter(2, log, "b", asyncio.Event())
        )  # holds space 2, waits for the slot
        await asyncio.sleep(0.05)
        b.cancel()
        await asyncio.gather(b, return_exceptions=True)

        c = asyncio.create_task(_enter(2, log, "c", c_go))  # space 2 must be free again
        a_go.set()
        await _until(lambda: ("in", "c") in log)
        c_go.set()
        await asyncio.gather(a, c)
        assert await waiting_spaces() == 0

    async def test_an_error_in_the_body_releases_everything(self):
        with pytest.raises(RuntimeError):
            async with graph_turn(7):
                raise RuntimeError("boom")

        assert await waiting_spaces() == 0
        async with graph_turn(7):
            pass


class TestTheTableDoesNotGrow:
    async def test_an_entry_exists_only_while_someone_holds_or_waits(self):
        for space_id in range(200):
            async with graph_turn(space_id):
                assert await waiting_spaces() == 1
        assert await waiting_spaces() == 0

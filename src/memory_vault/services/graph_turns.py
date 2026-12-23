"""
Waiting for a turn in a space inside this process, without a pool connection.

A graph write and an entity merge take the space row FOR NO KEY UPDATE, so in
one space they run one after the other (see `extraction.graph_writer`). If every
write took a pool connection first and then waited at the database, the waiting
ones would use up the pool, and every other request that needs the database
(a search, a list, storing a memory in another space) would wait for a free
connection until the row is released.

So they queue here first, before they ask the pool for anything:

1. One at a time per space (an asyncio lock per space id). At most one
   connection per space waits at the database.
2. Then one of a few slots shared by all spaces. The number of slots is a third
   of the pool's size (at least 1), so even when other processes hold several
   spaces at once, the writes of this process cannot use more than that.

The order is always the space first and the slot second, and nobody who holds a
slot ever waits for a space lock, so the two waits cannot form a cycle. A write
that is waiting for its space holds no slot and no connection.

This only keeps this process from filling its own pool. The database lock stays
the thing that keeps writers apart, and the only thing correctness depends on:
other processes (the command line, the scheduler, a second app process) do not
see these locks. A purge runs in such a process, so it does not use them.

The table of space locks has an entry only while someone holds or waits for it.
The state belongs to one event loop (asyncio locks cannot be shared between
loops), so a second loop (tests, the command line) has its own. Its slot count
comes from the pool's size when the loop first needs it.
"""

from __future__ import annotations

import asyncio
import weakref
from asyncio import Lock, Semaphore
from contextlib import asynccontextmanager

from memory_vault.models.db import get_pool


class _Space:
    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = Lock()
        self.users = 0  # holders and waiters


class _Turns:
    def __init__(self, slots: int) -> None:
        self.slots = Semaphore(slots)
        self.spaces: dict[int, _Space] = {}


_by_loop: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def slots_for(pool_size: int) -> int:
    """How many graph writes and merges may hold a connection at once."""
    return max(1, pool_size // 3)


async def _turns() -> _Turns:
    loop = asyncio.get_running_loop()
    turns = _by_loop.get(loop)
    if turns is None:
        pool = await get_pool()
        turns = _by_loop.get(loop)  # another task may have made it meanwhile
        if turns is None:
            turns = _Turns(slots_for(pool.max_size))
            _by_loop[loop] = turns
    return turns


@asynccontextmanager
async def graph_turn(space_id: int):
    """Wait for this space's turn and a slot; hold both for the body.

    A cancelled waiter leaves nothing taken: the locks release themselves, and
    the entry is dropped when nobody is left.
    """
    turns = await _turns()
    space = turns.spaces.get(space_id)
    if space is None:
        space = turns.spaces[space_id] = _Space()
    space.users += 1
    try:
        async with space.lock:
            async with turns.slots:
                yield
    finally:
        space.users -= 1
        if space.users == 0 and turns.spaces.get(space_id) is space:
            del turns.spaces[space_id]


async def waiting_spaces() -> int:
    """How many spaces have a holder or a waiter. For tests."""
    return len((await _turns()).spaces)

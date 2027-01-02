"""
Heavy work on texts takes turns: one job of each kind at a time in the process.

The wait for a turn happens on the event loop, before a worker thread is taken.
Waiting in a thread would use up the threads that searches need. Turns are given
in the order they were asked for.
"""

from __future__ import annotations

import asyncio
import contextvars
import weakref
from collections.abc import Callable
from typing import Any

# asyncio locks belong to one event loop, so each loop has its own.
_by_loop: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


async def run_in_turn(kind: str, work: Callable, *args: Any) -> Any:
    """Run `work(*args)` in a worker thread when it is this caller's turn.

    A thread cannot be stopped. A caller that is cancelled leaves at once, and
    the turn is given back when the work has really ended.
    """
    loop = asyncio.get_running_loop()
    lock = _by_loop.setdefault(loop, {}).setdefault(kind, asyncio.Lock())
    await lock.acquire()

    def give_back(done: asyncio.Future) -> None:
        lock.release()
        if not done.cancelled():
            done.exception()  # seen here, also when the caller has left

    try:
        running = loop.run_in_executor(None, contextvars.copy_context().run, work, *args)
    except BaseException:
        lock.release()
        raise
    running.add_done_callback(give_back)
    return await asyncio.shield(running)

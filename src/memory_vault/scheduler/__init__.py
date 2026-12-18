"""
Opt-in scheduler.

Memory Vault runs nothing on a timer unless you start ``memory-vault scheduler``
and add a schedule with ``memory-vault schedule add``. Schedules live in the
``schedules`` table and fire a short, fixed list of Memory Vault's own
operations (see ``operations.py``).

The cron parser and the polling loop are adapted from The Brain's scheduler
(MIT, MihaiBuilds): https://github.com/MihaiBuilds/the-brain
"""

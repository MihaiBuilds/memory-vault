"""
The scheduler loop: fires due schedules until stopped.

Adapted from The Brain's ``src/scheduler/daemon.py`` (MIT, MihaiBuilds):
https://github.com/MihaiBuilds/the-brain

What carries over: polling every 10 seconds, firing due rows one at a time, and
skip-not-catch-up (the next fire time is computed from now, so a schedule that
fell behind fires once, not once per missed slot).

What differs, on purpose:

- The next fire time is saved BEFORE the operation runs, so a crash or a hang
  in the operation cannot make the same slot fire again on the next tick.
- A row with a bad or never-matching cron, an operation that is not on the
  list, or arguments that fail the check is disabled and marked failed. It is
  not retried every tick, and it never fires.
- Only Memory Vault's own operations run (see ``operations.py``). There are no
  workflows, runs or heartbeat tables, and the outcome of the last run is kept
  on the schedule row.
- One scheduler per database: it holds a Postgres advisory lock on a
  connection of its own, and exits non-zero if it cannot take the lock or loses
  it.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from memory_vault.config import settings
from memory_vault.models.db import (
    DatabaseUnavailable,
    connect_limit,
    execute_query,
    fetch_all,
)
from memory_vault.redaction import redact_secrets
from memory_vault.scheduler import operations
from memory_vault.scheduler.cron import CronExpression, InvalidCronError

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 10
MAX_ERROR_LENGTH = 300

# Every connection `memory-vault scheduler` opens gives up on a statement that
# runs this long. Far above a normal purge or index warm-up, short enough that
# a hung statement does not hold the loop for good. A constant, not a setting:
# there is nothing to validate and nothing to mis-set.
STATEMENT_TIMEOUT_MS = 10 * 60 * 1000

# A fixed key, so every scheduler against one database contends for one lock.
ADVISORY_LOCK_KEY = 0x4D56534348  # "MVSCH"


def connection_options() -> str:
    """The libpq `options` string that sets the statement timeout.

    Passed to `psycopg` as a keyword argument, never pasted into a connection
    URL. The value must be a positive integer: 0 would turn the timeout off.
    """
    value = STATEMENT_TIMEOUT_MS
    if type(value) is not int or value <= 0:
        raise ValueError("the scheduler's statement timeout must be a positive whole number")
    return f"-c statement_timeout={value}"


def shorten_error(error: object) -> str:
    """Return `error` as text safe to store or log: no secrets, bounded length.

    The rules live in `memory_vault.redaction`, shared with `memory-vault diagnose`.
    """
    return redact_secrets(str(error))[:MAX_ERROR_LENGTH]


def _log_failure(message: str, error: object, *args: object) -> None:
    """Log `message` with the redacted text of `error`.

    The traceback is attached only when DEBUG logging is on: it carries the raw
    exception message, which `shorten_error` exists to keep out of the log file.
    """
    logger.error(
        message + ": %s",
        *args,
        shorten_error(error),
        exc_info=error if logger.isEnabledFor(logging.DEBUG) else None,
    )


async def _due_schedules(now: datetime) -> list[dict[str, Any]]:
    """Enabled schedules whose `next_run_at` is at or before `now`, most overdue first."""
    return await fetch_all(
        """SELECT name, operation, arguments, cron_expression
           FROM schedules
           WHERE enabled = true AND next_run_at <= %s
           ORDER BY next_run_at ASC, name ASC""",
        (now,),
    )


async def _disable(name: str, now: datetime, reason: str) -> None:
    """Take a broken row out of rotation and record why. It will not fire again."""
    logger.warning("Schedule %r disabled: %s", name, shorten_error(reason))
    await execute_query(
        """UPDATE schedules
           SET enabled = false, last_run_at = %s, last_status = 'failed', last_error = %s
           WHERE name = %s""",
        (now, shorten_error(reason), name),
    )


async def _fire_one(schedule: dict[str, Any], now: datetime) -> None:
    name = schedule["name"]
    operation_name = schedule["operation"]

    try:
        cron = CronExpression.parse(schedule["cron_expression"])
        next_fire = cron.next_fire_after(now)
    except (InvalidCronError, ValueError) as exc:
        await _disable(name, now, f"bad cron expression: {exc}")
        return

    try:
        operation = operations.get_operation(operation_name)
        arguments = operations.validate_arguments(operation_name, schedule["arguments"])
    except (operations.UnknownOperationError, operations.InvalidArgumentsError) as exc:
        await _disable(name, now, f"not run: {exc}")
        return

    # Saved before the operation runs: whatever happens next, this slot is spent.
    await execute_query(
        "UPDATE schedules SET next_run_at = %s WHERE name = %s",
        (next_fire, name),
    )

    status = "ok"
    result: dict[str, Any] | None = None
    error: str | None = None
    try:
        result = await operation.run(arguments)
        if not isinstance(result, dict) or result.get("success") is not True:
            status = "failed"
            error = shorten_error(
                result.get("error", "operation reported failure")
                if isinstance(result, dict)
                else "operation returned no result"
            )
    except Exception as exc:
        _log_failure("Schedule %r: %s failed", exc, name, operation_name)
        status = "failed"
        error = shorten_error(f"{type(exc).__name__}: {exc}")

    if status == "ok" and result is not None:
        logger.info(
            "Scheduled run: schedule=%r operation=%s arguments=%s %s",
            name,
            operation_name,
            arguments,
            " ".join(f"{k}={v}" for k, v in result.items() if k in ("purged", "remaining")),
        )
    else:
        logger.warning(
            "Scheduled run failed: schedule=%r operation=%s arguments=%s error=%s",
            name,
            operation_name,
            arguments,
            error,
        )

    await execute_query(
        """UPDATE schedules
           SET last_run_at = %s, last_status = %s, last_result = %s, last_error = %s
           WHERE name = %s""",
        (now, status, Jsonb(result) if result is not None else None, error, name),
    )


async def tick(now: datetime) -> None:
    """Run one poll cycle: fire every schedule that is due at `now`, one at a time.

    One schedule's failure never stops the next. Pure async function with no
    signals and no sleeping, so tests drive it with a fixed clock.
    """
    for schedule in await _due_schedules(now):
        try:
            await _fire_one(schedule, now)
        except Exception as exc:
            # Bookkeeping failed (a database hiccup). Keep the loop alive; the
            # row stays due and is looked at again on the next tick.
            _log_failure("Unexpected error handling schedule %r", exc, schedule["name"])


async def acquire_lock() -> psycopg.AsyncConnection | None:
    """Take the scheduler's advisory lock on a connection of its own.

    Returns that connection, which the caller keeps open for as long as it
    wants to hold the lock, or None if another scheduler holds it. A session
    lock lives on the connection, so a pooled connection would not do: it goes
    back to the pool and the lock goes with it.
    """
    try:
        conn = await psycopg.AsyncConnection.connect(
            settings.database_url,
            autocommit=True,
            options=connection_options(),
            **connect_limit(),
        )
    except psycopg.OperationalError as exc:
        raise DatabaseUnavailable(
            "could not connect to the database", server_words=str(exc)
        ) from None
    try:
        cur = await conn.execute("SELECT pg_try_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))
        row = await cur.fetchone()
        if row is not None and row[0] is True:
            return conn
    except BaseException:
        await conn.close()
        raise
    await conn.close()
    return None


async def lock_is_held(conn: psycopg.AsyncConnection) -> bool:
    """True if `conn` is alive and still holds the scheduler's advisory lock."""
    try:
        cur = await conn.execute(
            """SELECT 1 FROM pg_locks
               WHERE locktype = 'advisory' AND granted AND pid = pg_backend_pid()
                 AND classid = %s AND objid = %s""",
            (ADVISORY_LOCK_KEY >> 32, ADVISORY_LOCK_KEY & 0xFFFFFFFF),
        )
        return await cur.fetchone() is not None
    except Exception:
        return False


async def run_scheduler(
    *,
    poll_interval: float = POLL_INTERVAL_SECONDS,
    stop: asyncio.Event | None = None,
    install_signal_handlers: bool = True,
) -> int:
    """Run the loop until stopped. Returns the process exit code.

    0 after a clean stop (SIGTERM, SIGINT or `stop`). Non-zero if another
    scheduler holds the lock, or if this one loses its lock connection, for
    example after a database restart. The container's restart policy, or the
    user, starts it again.

    The connection pool must already be open.
    """
    stop = stop or asyncio.Event()

    lock_conn = await acquire_lock()
    if lock_conn is None:
        message = "Another scheduler is already running against this database; exiting."
        logger.error(message)
        print(message, file=sys.stderr)
        return 1

    if install_signal_handlers:
        running = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT):
            running.add_signal_handler(signum, stop.set)

    logger.info("Scheduler started (poll every %ss)", poll_interval)
    exit_code = 0
    try:
        while not stop.is_set():
            # Checked every tick: without the lock a second scheduler could
            # start while this one still fires, and both would run each slot.
            if not await lock_is_held(lock_conn):
                message = "Scheduler lost its lock connection; exiting."
                logger.error(message)
                print(message, file=sys.stderr)
                exit_code = 1
                break

            try:
                await tick(datetime.now(UTC))
            except Exception as exc:
                _log_failure("Scheduler tick raised; continuing", exc)

            try:
                # Sleep on the stop event so a signal wakes us at once.
                await asyncio.wait_for(stop.wait(), timeout=poll_interval)
            except TimeoutError:
                pass
    finally:
        if install_signal_handlers:
            for signum in (signal.SIGTERM, signal.SIGINT):
                running.remove_signal_handler(signum)
        await lock_conn.close()
        logger.info("Scheduler exited")

    return exit_code

"""
Creating, listing and removing schedules. Used by `memory-vault schedule`.

Schedules are created from the command line only. There is no REST or MCP
route to add one, so text an agent reads cannot set up deletion that keeps
running after the session ends.

These functions use the shared connection pool but never open or close it.
Every refusal raises `ScheduleError` before anything is written.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime
from typing import Any

import psycopg.errors
from psycopg.types.json import Jsonb

from memory_vault.models.db import execute_query, execute_returning, fetch_all
from memory_vault.scheduler.cron import CronExpression, InvalidCronError
from memory_vault.scheduler.operations import (
    InvalidArgumentsError,
    UnknownOperationError,
    validate_arguments,
)
from memory_vault.services.maintenance import DEFAULT_PURGE_AGE_DAYS

# The same rule as space names.
NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")
NAME_MAX_LENGTH = 64

_INTEGER = re.compile(r"[+-]?[0-9]+")

# C0 and C1 control characters, including ESC, newline and DEL.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# Unicode categories that print nothing or move text around: Cf (right-to-left
# override, zero width space, BOM, soft hyphen), Zl and Zp (line and paragraph
# separators). The control characters above are category Cc.
_INVISIBLE_CATEGORIES = frozenset({"Cf", "Zl", "Zp"})


def printable(value: object) -> str:
    """Return `value` as text with control characters replaced, for the terminal.

    Names are checked when a schedule is added, but a row edited in the database
    can hold anything, and `schedule list` prints what is stored.
    """
    text = _CONTROL.sub("?", str(value))
    return "".join("?" if unicodedata.category(c) in _INVISIBLE_CATEGORIES else c for c in text)


class ScheduleError(ValueError):
    """A schedule could not be added. The message is safe to show the user."""


def _parse_older_than(value: str) -> int:
    if not _INTEGER.fullmatch(value.strip()):
        raise ScheduleError(f"--older-than must be a whole number of days, got {value!r}")
    return int(value)


async def add_schedule(
    name: str,
    cron: str,
    operation: str,
    older_than: str | None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate and store a schedule. Returns the stored row."""
    name = name.strip()
    if not NAME_PATTERN.fullmatch(name) or len(name) > NAME_MAX_LENGTH:
        raise ScheduleError(
            f"Invalid schedule name: {name!r}. Use lowercase letters, digits and hyphens "
            f"(max {NAME_MAX_LENGTH}), starting with a letter or digit."
        )

    try:
        parsed = CronExpression.parse(cron)
    except InvalidCronError as exc:
        raise ScheduleError(str(exc)) from exc

    arguments: dict[str, Any] = {}
    if older_than is not None:
        if operation != "purge-forgotten":
            raise ScheduleError("--older-than only applies to the purge-forgotten operation")
        arguments["older_than_days"] = _parse_older_than(older_than)

    try:
        validate_arguments(operation, arguments)
    except (UnknownOperationError, InvalidArgumentsError) as exc:
        raise ScheduleError(str(exc)) from exc

    next_run = parsed.next_fire_after(now or datetime.now(UTC))
    try:
        row = await execute_returning(
            """INSERT INTO schedules (name, operation, arguments, cron_expression, next_run_at)
               VALUES (%s, %s, %s, %s, %s)
               RETURNING name, operation, arguments, cron_expression, enabled, next_run_at""",
            (name, operation, Jsonb(arguments), str(parsed), next_run),
        )
    except psycopg.errors.UniqueViolation as exc:
        raise ScheduleError(f"A schedule named {name!r} already exists.") from exc
    assert row is not None
    return row


async def list_schedules() -> list[dict[str, Any]]:
    """Return every schedule, with the purge age in days where one applies.

    The age is shown as stored, even when it would fail the check at fire time,
    so a hand-edited row is visible rather than hidden.
    """
    rows = await fetch_all(
        """SELECT name, operation, arguments, cron_expression, enabled, next_run_at,
                  last_run_at, last_status, last_result, last_error
           FROM schedules ORDER BY name"""
    )
    for row in rows:
        row["purge_age_days"] = None
        if row["operation"] == "purge-forgotten":
            arguments = row["arguments"] if isinstance(row["arguments"], dict) else {}
            row["purge_age_days"] = arguments.get("older_than_days", DEFAULT_PURGE_AGE_DAYS)
    return rows


async def remove_schedule(name: str) -> bool:
    """Delete a schedule by name. Returns False if there was none."""
    return await execute_query("DELETE FROM schedules WHERE name = %s", (name,)) > 0

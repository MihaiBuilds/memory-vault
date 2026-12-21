"""
The operations a schedule may fire.

A schedule row is data, and data must never choose code. `OPERATIONS` is a
fixed mapping from operation name to a function defined in this file. Nothing
looks a function up by `getattr`, by module name or by import, and nothing
here starts a process or opens a network connection.

Every operation has a strict argument check: only the keys it knows, integers
that are not booleans, within a stated range. The same check runs when a
schedule is added and again when it fires, so a row edited by hand in the
database is held to the same rules.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from memory_vault.services.maintenance import (
    DEFAULT_PURGE_AGE_DAYS,
    purge_forgotten_memories,
    warm_index,
)

# A scheduled purge keeps at least a week of forgotten memories, so an
# accidental `forget` can be caught after an unattended run. A manual purge on
# the CLI is not limited by this. The MCP tool never deletes.
MIN_SCHEDULED_PURGE_DAYS = 7
# Far above any sensible retention, and far below Postgres integer overflow in
# make_interval. A larger value only makes the purge delete less.
MAX_SCHEDULED_PURGE_DAYS = 3650


class InvalidArgumentsError(ValueError):
    """The arguments of a schedule fail the operation's check."""


class UnknownOperationError(ValueError):
    """The operation name is not in `OPERATIONS`."""


def _check_purge_forgotten(arguments: dict[str, Any]) -> dict[str, Any]:
    unknown = set(arguments) - {"older_than_days"}
    if unknown:
        raise InvalidArgumentsError(f"unknown argument(s): {sorted(map(str, unknown))}")

    days = arguments.get("older_than_days", DEFAULT_PURGE_AGE_DAYS)
    # bool is a subclass of int, and True would otherwise pass as a 1-day age.
    if type(days) is not int:
        raise InvalidArgumentsError("older_than_days must be an integer")
    if not MIN_SCHEDULED_PURGE_DAYS <= days <= MAX_SCHEDULED_PURGE_DAYS:
        raise InvalidArgumentsError(
            f"older_than_days must be between {MIN_SCHEDULED_PURGE_DAYS} and "
            f"{MAX_SCHEDULED_PURGE_DAYS}; a scheduled purge keeps at least "
            f"{MIN_SCHEDULED_PURGE_DAYS} days of forgotten memories"
        )
    return {"older_than_days": days}


def _check_no_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    if arguments:
        raise InvalidArgumentsError("this operation takes no arguments")
    return {}


async def run_purge_forgotten(arguments: dict[str, Any]) -> dict[str, Any]:
    days = arguments["older_than_days"]
    counts = await purge_forgotten_memories(days)
    return {"success": True, **counts, "older_than_days": days}


async def run_warm_index(arguments: dict[str, Any]) -> dict[str, Any]:
    return {"success": True, "elapsed_ms": await warm_index()}


@dataclass(frozen=True)
class Operation:
    check: Callable[[dict[str, Any]], dict[str, Any]]
    run: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


OPERATIONS: dict[str, Operation] = {
    "purge-forgotten": Operation(check=_check_purge_forgotten, run=run_purge_forgotten),
    "warm-index": Operation(check=_check_no_arguments, run=run_warm_index),
}


def get_operation(name: object) -> Operation:
    """Return the operation called `name`, or raise `UnknownOperationError`."""
    # `name in OPERATIONS` rather than a lookup that could fall back to an
    # attribute: only the keys of the mapping are operations.
    if not isinstance(name, str) or name not in OPERATIONS:
        raise UnknownOperationError(f"unknown operation: {str(name)[:64]!r}")
    return OPERATIONS[name]


def validate_arguments(name: object, arguments: object) -> dict[str, Any]:
    """Check `arguments` for operation `name` and return them normalised.

    Raises `UnknownOperationError` or `InvalidArgumentsError`.
    """
    operation = get_operation(name)
    if not isinstance(arguments, dict):
        raise InvalidArgumentsError("arguments must be an object")
    return operation.check(arguments)

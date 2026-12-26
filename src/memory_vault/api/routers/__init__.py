"""API routers — one per resource."""

from __future__ import annotations

from fastapi.exceptions import RequestValidationError

from memory_vault import input_checks
from memory_vault.services.search import resolve_space_names


def refuse_query_value(name: str, problem: str | None) -> None:
    """Answer 422 in FastAPI's own form for a query parameter that is refused."""
    if problem:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("query", name), "msg": problem, "input": None}]
        )


async def unknown_space(space: str | None) -> list[str]:
    """Check the `space` parameter of a list and name it if no space has it.

    The caller lists nothing for an unknown name, without looking again: a space
    created in between must not turn up under a name that is reported unknown.
    """
    refuse_query_value("space", input_checks.space_filter("space", space))
    if space is None:
        return []
    _ids, unknown = await resolve_space_names([space])
    return unknown

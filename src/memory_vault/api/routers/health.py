"""Health check endpoint — no auth required."""

from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Response, status

from memory_vault import __version__
from memory_vault.api.schemas import HealthResponse
from memory_vault.models.db import health_check
from memory_vault.services.embedding import MODEL_NAME

router = APIRouter(prefix="/api", tags=["health"])

# How long a database check is reused. The route is open to anyone who can
# reach the port, so every call must not cost a database connection. Short
# enough that a database that stops shows as degraded within this time.
HEALTH_CACHE_SECONDS = 5.0

_cached: dict | None = None
_cached_at = 0.0
_check_lock: asyncio.Lock | None = None


def _reset_cache() -> None:
    """Forget the last answer. For tests."""
    global _cached, _cached_at, _check_lock
    _cached = None
    _cached_at = 0.0
    _check_lock = None


async def _database_status() -> dict:
    """The database check, shared by calls that arrive within the cache time.

    Calls at the same moment wait for one check instead of each running their
    own.
    """
    global _cached, _cached_at, _check_lock
    if _cached is not None and time.monotonic() - _cached_at < HEALTH_CACHE_SECONDS:
        return _cached
    if _check_lock is None:
        _check_lock = asyncio.Lock()
    async with _check_lock:
        if _cached is not None and time.monotonic() - _cached_at < HEALTH_CACHE_SECONDS:
            return _cached
        result = await health_check()
        _cached, _cached_at = result, time.monotonic()
        return result


@router.get("/health", response_model=HealthResponse)
async def get_health(response: Response) -> HealthResponse:
    """Return API and database health status.

    Returns HTTP 200 when the database is reachable, HTTP 503 when it is not.
    The body always carries the same shape (embedding_model, version) so
    operators curling the endpoint keep the debug context regardless of
    outcome. The Docker HEALTHCHECK relies on the status code alone.

    The database answer is reused for a few seconds (`HEALTH_CACHE_SECONDS`).
    """
    db = await _database_status()
    healthy = db["status"] == "healthy"
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return HealthResponse(
        status="ok" if healthy else "degraded",
        database="connected" if healthy else "error",
        embedding_model=MODEL_NAME,
        version=__version__,
    )

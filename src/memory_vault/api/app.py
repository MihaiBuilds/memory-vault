"""
FastAPI application factory.

Builds the Memory Vault REST API with routers, middleware, CORS, the request
checks and rate limit, and lifespan-managed database pool.
"""

from __future__ import annotations

import logging
import math
import os
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from memory_vault import __version__, input_checks
from memory_vault.api.deps import auth_enabled
from memory_vault.api.middleware import (
    RequestIDMiddleware,
    ServerErrorResponder,
    server_error_response,
)
from memory_vault.api.request_guard import RequestGuard, listed_origins
from memory_vault.api.routers import chat, chunks, graph, health, ingest, search, spaces
from memory_vault.config import InvalidSetting, env_int
from memory_vault.logging_config import configure_logging
from memory_vault.mcp.http_transport import mcp_http_lifespan, mount_mcp_http
from memory_vault.models.db import close_pool, init_pool

configure_logging()
logger = logging.getLogger(__name__)

# How deep a refused body is repeated in a 422.
_ECHO_DEPTH = 32


def _encodable(value: object, depth: int = 0) -> object:
    """`value`, which came from a request, as it can always be sent back as JSON.

    Half a character, NaN, Infinity, bytes that are not UTF-8 and very deep
    nesting each turned the 422 itself into a server error.
    """
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return input_checks.replace_half_characters(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if depth >= _ECHO_DEPTH:
        return None
    if isinstance(value, dict):
        return {_encodable(str(k)): _encodable(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_encodable(v, depth + 1) for v in value]
    # An exception object in an error's context: its words are already in `msg`.
    return {}


@asynccontextmanager
async def _lifespan(app: FastAPI):
    await init_pool(min_size=2, max_size=10)
    logger.info("API started — database pool ready")
    try:
        # The Streamable HTTP transport cannot serve a request until its
        # session manager is running, and a mounted app's own lifespan is never
        # run for it. A no-op when the transport is off or failed to build.
        async with mcp_http_lifespan(app):
            yield
    finally:
        await close_pool()
        logger.info("API stopped — database pool closed")


def create_app() -> FastAPI:
    app = FastAPI(
        title="Memory Vault API",
        description=(
            "Local-first AI memory system — hybrid search, ingestion, "
            "and management for your personal memory store."
        ),
        version=__version__,
        lifespan=_lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
    )

    rate_limit = env_int("API_RATE_LIMIT_PER_MIN", 120)
    if rate_limit < 1:
        raise InvalidSetting(
            f"API_RATE_LIMIT_PER_MIN must be 1 or more, got {rate_limit}. "
            "Leave it unset to use the default (120)."
        )

    cors_setting = os.getenv("API_CORS_ORIGINS", "*")
    login_off = not auth_enabled()
    if login_off:
        logger.warning(
            "Login is off (API_AUTH_ENABLED=false): requests are not checked for a token. "
            "Use this only on a machine that no one else can reach. Pages from other origins "
            "are refused unless API_CORS_ORIGINS lists them, and '*' counts as no origin."
        )
        # With login off '*' means nothing, so a page is only readable when the
        # operator named it.
        origins = listed_origins(cors_setting)
    else:
        origins = _parse_cors_origins(cors_setting)

    # Added innermost first. A request meets the id layer, then CORS, then the
    # layer that answers 500, then the request checks, so that an early refusal
    # and a server error both carry the CORS headers of an allowed page and the
    # request id.
    app.add_middleware(RequestGuard, requests_per_minute=rate_limit, cors_origins_raw=cors_setting)
    app.add_middleware(ServerErrorResponder)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestIDMiddleware)

    @app.exception_handler(RequestValidationError)
    async def _invalid_request(request: Request, exc: RequestValidationError):
        # Chat errors name the field only, without what was sent.
        chat_request = request.scope.get("endpoint") in (chat.chat, chat.chat_stream)
        errors = []
        for error in exc.errors():
            entry = {key: _encodable(value) for key, value in error.items()}
            # Our own checks name the field and never repeat its value.
            if "input" in entry and (chat_request or error.get("type") == "value_error"):
                entry["input"] = None
            errors.append(entry)
        return JSONResponse(status_code=422, content={"detail": errors})

    @app.exception_handler(psycopg.OperationalError)
    async def _db_unavailable(_request: Request, exc: psycopg.OperationalError):
        logger.warning("Database unavailable: %s", exc)
        return JSONResponse(
            status_code=503,
            content={
                "detail": ("Database temporarily unavailable. Please retry shortly."),
            },
            headers={"Retry-After": "5"},
        )

    @app.exception_handler(Exception)
    async def _unhandled(_request: Request, exc: Exception):
        # Let FastAPI handle HTTPException / RequestValidationError naturally —
        # this is the catch-all that prevents stack traces leaking on 500s.
        # `ServerErrorResponder` answers first; this handler is for an error in
        # the id or CORS layer, and also sees one in an answer that had already
        # begun.
        if isinstance(exc, HTTPException):
            raise exc
        logger.exception("Unhandled error in request")
        return server_error_response()

    app.include_router(health.router)
    app.include_router(search.router)
    app.include_router(chunks.router)
    app.include_router(spaces.router)
    app.include_router(ingest.router)
    app.include_router(graph.router)
    app.include_router(chat.router)

    # Before the SPA fallback, and that ordering is load-bearing: Starlette
    # matches routes in registration order and the catch-all below matches
    # everything. Mounted after it, MCP requests would receive the React
    # bundle with HTTP 200 rather than an error — the worst failure shape,
    # since a client sees success and unparseable content.
    mount_mcp_http(app)

    static_dir = Path(__file__).parent / "static"
    index_file = static_dir / "index.html"
    if static_dir.exists() and index_file.exists():
        app.mount(
            "/assets",
            StaticFiles(directory=str(static_dir / "assets")),
            name="assets",
        )

        @app.get("/{full_path:path}", include_in_schema=False)
        async def spa_fallback(request: Request, full_path: str):
            """Serve the React bundle for any non-API path (SPA deep-link support)."""
            if full_path.startswith(("api/", "docs", "redoc", "openapi.json")):
                raise HTTPException(status_code=404)
            # Security-critical: do not bypass _safe_static_path. It blocks
            # path-traversal (`../../etc/passwd`) on this unauthenticated route.
            candidate = _safe_static_path(static_dir, full_path)
            if not full_path or candidate is None or not candidate.is_file():
                return FileResponse(index_file)
            return FileResponse(candidate)

    return app


def _safe_static_path(static_root: Path, full_path: str) -> Path | None:
    """
    Resolve `full_path` against `static_root` and return the resolved path
    only if it stays within `static_root`. Returns None on traversal
    attempts (e.g. '../../etc/passwd') so the caller can fall back to
    serving the SPA shell.

    Security-critical: this is the only guard between the unauthenticated
    SPA fallback route and arbitrary file reads on the host filesystem.
    Do not bypass.

    Defense in depth — three layers, each sufficient on its own:
      1. Reject empty / null-byte / leading-slash inputs.
      2. Reject explicit traversal segments before path composition.
      3. After resolution, enforce that the candidate stays inside the
         trusted root via os.path.commonpath (the sanitizer pattern
         recognized by CodeQL's py/path-injection query).
    """
    if not full_path or "\x00" in full_path:
        return None
    # Strip leading slashes/backslashes so absolute user input cannot
    # override the trusted root on any platform.
    normalized = full_path.lstrip("/\\")
    requested = Path(normalized)
    if any(part in {"", ".", ".."} for part in requested.parts):
        return None
    try:
        root_real = os.path.realpath(static_root)
        candidate_real = os.path.realpath(os.path.join(root_real, normalized))
    except (ValueError, OSError):
        return None
    if os.path.commonpath([root_real, candidate_real]) != root_real:
        return None
    return Path(candidate_real)


def _parse_cors_origins(value: str) -> list[str]:
    value = value.strip()
    if not value or value == "*":
        return ["*"]
    return [o.strip() for o in value.split(",") if o.strip()]

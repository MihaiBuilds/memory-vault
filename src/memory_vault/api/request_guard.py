"""
Checks that run before a request reaches the application.

One layer, written against the ASGI interface itself rather than as a
`BaseHTTPMiddleware`: it has to decide before the body is read, it has to count
bytes as they arrive, and it must leave streaming answers and the client's
disconnect alone. A layer built on `BaseHTTPMiddleware` would sit between the
server and the application and own their message streams.

In the order they run:

1. With login off, the request must come from a name the server answers to
   (`Host`) and from a page it knows (`Origin`). MCP over HTTP keeps its own
   checks of both and is left to them.
2. Who the caller is. A request that carries a bearer token is checked against
   the database, whatever else is true of it. A valid token is counted against
   its own limit; every other caller (no header, or a token that is not valid)
   is counted against the address it came from.
3. A route that needs a token and has none that is valid is answered 401 here,
   before any of the body is read.
4. The body has a limit per route. It is judged by `Content-Length` before the
   first byte is read and, when there is none or it is wrong, by the bytes that
   arrive.
5. A multipart upload must reach its closing boundary. One that ends before it
   is answered 400, and the route never starts, so nothing of it is stored.

The routes keep their own token check. This layer is the first line, not the
only one.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict, deque
from urllib.parse import urlsplit

import psycopg
from psycopg_pool import PoolTimeout
from python_multipart.multipart import parse_options_header

from memory_vault.api.deps import (
    TokenLookup,
    TokenStatus,
    auth_enabled,
    look_up_token,
)
from memory_vault.mcp.http_transport import MCP_MOUNT_PATH

logger = logging.getLogger(__name__)

MIB = 1024 * 1024

# Body limits per route. The file limits are the existing per-file and
# per-batch limits plus 1 MiB for the form data around the files. JSON is large
# enough for a 1,000,000-character text in which every character is escaped.
JSON_BODY_LIMIT = 16 * MIB
FILE_BODY_LIMIT = 25 * MIB + MIB
BATCH_BODY_LIMIT = 100 * MIB + MIB

_FILE_PATH = "/api/ingest/file"
_BATCH_PATH = "/api/ingest/files"
_UPLOAD_PATHS = frozenset({_FILE_PATH, _BATCH_PATH})

# The longest boundary the multipart parser takes.
_MAX_BOUNDARY_BYTES = 256
_INCOMPLETE = "The upload ended before it was complete. Nothing was stored. Send it again."

# Paths that are never counted against a limit: the container's own health
# check and the generated documentation. A GET or HEAD for the dashboard page
# and its files (anything outside /api/) is not counted either: see `_is_page`.
_NOT_LIMITED = frozenset({"/api/health", "/docs", "/redoc", "/openapi.json"})
_OPEN_API_PATH = "/api/health"

# A real token is 46 characters. Anything much longer is not one, and is not
# worth a database round trip.
_MAX_TOKEN_CHARS = 256

# Token lookups share the pool; at most this many run at once.
_LOOKUPS_AT_ONCE = 4
# How long one request waits in all: for its turn to look up, then for a
# connection. Without one limit over both, requests that arrive together while
# the database is down are refused a few at a time, long after each other.
_LOOKUP_SECONDS = 30.0

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})
_HOST_SHAPE = re.compile(r"(?P<host>\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def body_limit_for(path: str) -> int:
    """The largest request body, in bytes, that `path` accepts."""
    if path == _FILE_PATH:
        return FILE_BODY_LIMIT
    if path == _BATCH_PATH:
        return BATCH_BODY_LIMIT
    return JSON_BODY_LIMIT


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


class RateLimiter:
    """Sliding-window limit per key, in memory.

    Keys are `token:<id>` for a valid token and `address:<ip>` for everyone
    else. A bucket with no hits left in the window is dropped, so the table
    does not grow with every address that ever called. Buckets are kept in the
    order of their last hit, which keeps the dropping cheap and exact: only the
    front of the table can be stale.
    """

    def __init__(self, per_minute: int, window: float = 60.0) -> None:
        self._limit = per_minute
        self._window = window
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def _drop_stale(self, now: float) -> None:
        while self._hits:
            key = next(iter(self._hits))
            hits = self._hits[key]
            if hits and now - hits[-1] <= self._window:
                return
            del self._hits[key]

    def hit(self, key: str) -> int | None:
        """Count a request. Returns seconds to wait when the key is over its limit."""
        now = time.monotonic()
        self._drop_stale(now)

        hits = self._hits.get(key)
        if hits is None:
            hits = self._hits[key] = deque()
        while hits and now - hits[0] > self._window:
            hits.popleft()

        if len(hits) >= self._limit:
            return int(self._window - (now - hits[0])) + 1

        hits.append(now)
        self._hits.move_to_end(key)
        return None


# ---------------------------------------------------------------------------
# Reading the request
# ---------------------------------------------------------------------------


def _route_path(scope) -> str:
    """The request path relative to the mount point, the way the router sees it."""
    path = scope.get("path", "")
    root = scope.get("root_path", "")
    # The prefix comes off only at a "/" boundary, as Starlette does: a root
    # path of "/ap" is not a prefix of "/api".
    if root and path.startswith(root) and (path == root or path[len(root)] == "/"):
        path = path[len(root) :]
    return path or "/"


def _is_page(scope, path: str) -> bool:
    """A GET or HEAD for the dashboard page or one of its files.

    Anything at or under /api (which holds every route and the MCP mount) is
    never a page, whatever else the path looks like.
    """
    if scope.get("method", "GET") not in ("GET", "HEAD"):
        return False
    return not (path == "/api" or path.startswith("/api/"))


def _first_header(scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", ()):
        if key == name:
            return value.decode("latin-1")
    return None


def _count_headers(scope, name: bytes) -> int:
    return sum(1 for key, _ in scope.get("headers", ()) if key == name)


def _bearer_token(scope) -> str | None:
    """The token in the Authorization header, read the way the routes read it."""
    value = _first_header(scope, b"authorization")
    if not value:
        return None
    scheme, _, credentials = value.partition(" ")
    if scheme.lower() != "bearer" or not credentials:
        return None
    return credentials


def _client_address(scope) -> str:
    client = scope.get("client")
    return client[0] if client else "unknown"


def _is_mcp_path(path: str) -> bool:
    return path == MCP_MOUNT_PATH or path.startswith(MCP_MOUNT_PATH + "/")


def _token_applies(path: str) -> bool:
    """Whether a request to `path` is one that a token is meant to open.

    MCP over HTTP always is. The REST API is unless login is off, and its health
    route never is. Anything under /api/ that is not a known route counts too,
    so a route added later is covered from its first day.
    """
    if _is_mcp_path(path):
        return True
    if path == _OPEN_API_PATH:
        return False
    return auth_enabled() and path.startswith("/api/")


def _may_carry_a_body(scope) -> bool:
    """Whether the request declares a body, or is of a kind that has one."""
    if scope.get("method", "GET") not in ("GET", "HEAD", "OPTIONS"):
        return True
    length = _first_header(scope, b"content-length")
    if length is not None and length.strip() != "0":
        return True
    return _first_header(scope, b"transfer-encoding") is not None


def _upload_boundary(scope, path: str) -> bytes | None:
    """The boundary of a multipart upload, or None for any other request."""
    if path not in _UPLOAD_PATHS or scope.get("method") != "POST":
        return None
    # The same function the framework reads this header with.
    content_type, options = parse_options_header(_first_header(scope, b"content-type"))
    if content_type != b"multipart/form-data":
        return None
    return options.get(b"boundary")


# ---------------------------------------------------------------------------
# Login off: which names and which pages are answered
# ---------------------------------------------------------------------------


def normalise_origin(value: str) -> str | None:
    """`scheme://host[:port]` in the form a browser sends, or None if it isn't one.

    Default ports are dropped, the way a browser writes an origin. Anything with
    a path, query, fragment or user name is not an origin.
    """
    try:
        parts = urlsplit(value.strip())
        port = parts.port
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in _DEFAULT_PORTS or not host:
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username:
        return None
    if parts.password is not None:
        return None
    host = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS[parts.scheme]:
        return f"{parts.scheme}://{host}:{port}"
    return f"{parts.scheme}://{host}"


def listed_origins(raw: str) -> list[str]:
    """The origins named in `API_CORS_ORIGINS`, with `*` counting as nothing."""
    origins: list[str] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry or entry == "*":
            continue
        normal = normalise_origin(entry)
        if normal is None:
            logger.warning("API_CORS_ORIGINS entry ignored, it is not an origin: %r", entry)
            continue
        if normal not in origins:
            origins.append(normal)
    return origins


def _authority(origin: str) -> str:
    return origin.split("://", 1)[1]


def _host_matches(entry: str, host: str, port: str | None) -> bool:
    """One entry of a host list against a Host header, as MCP_HTTP_ALLOWED_HOSTS reads it.

    `name` matches that header exactly; `name:*` matches the name on any port.
    """
    entry = entry.lower()
    authority = host if port is None else f"{host}:{port}"
    if entry.endswith(":*"):
        return entry[:-2] == host
    return entry == authority


class _LoginOffChecks:
    """The Host and Origin rules that apply while login is off."""

    def __init__(self, cors_origins_raw: str) -> None:
        self.origins = listed_origins(cors_origins_raw)
        self.hosts = [_authority(o) for o in self.origins]

    def host_ok(self, host_header: str | None) -> bool:
        if host_header is None:
            return False
        shape = _HOST_SHAPE.fullmatch(host_header)
        if shape is None:
            return False
        host = shape.group("host").lower()
        port = shape.group("port")
        if port is not None and not 0 < int(port) <= 65535:
            return False
        if host in _LOOPBACK_HOSTS:
            return True
        return any(_host_matches(entry, host, port) for entry in self.hosts)

    def origin_ok(self, scope, origin_header: str | None) -> bool:
        if origin_header is None:
            return True
        origin = normalise_origin(origin_header)
        if origin is None:
            # Covers "null" too: it is never a page this server knows.
            return False
        if origin in self.origins:
            return True
        host = _first_header(scope, b"host") or ""
        return origin == normalise_origin(f"{scope.get('scheme', 'http')}://{host}")

    def refusal(self, scope) -> tuple[int, str] | None:
        if _count_headers(scope, b"host") != 1 or not self.host_ok(_first_header(scope, b"host")):
            return 400, (
                "This server does not answer to that host name. Use localhost, or list "
                "the name in API_CORS_ORIGINS (for example http://myhost:8000)."
            )
        origins = _count_headers(scope, b"origin")
        if origins > 1 or not self.origin_ok(scope, _first_header(scope, b"origin")):
            return 403, (
                "Requests from this page are not accepted. List its origin in "
                "API_CORS_ORIGINS to allow it."
            )
        return None


# ---------------------------------------------------------------------------
# Answering without the application
# ---------------------------------------------------------------------------


async def _respond(
    send,
    status: int,
    detail: str,
    headers: dict[str, str] | None = None,
    body_object: dict | None = None,
) -> None:
    """A complete JSON answer. The connection is closed after it, since the
    request body may not have been read.
    """
    body = json.dumps(body_object if body_object is not None else {"detail": detail}).encode()
    raw = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
        (b"connection", b"close"),
    ]
    for name, value in (headers or {}).items():
        raw.append((name.lower().encode("latin-1"), value.encode("latin-1")))
    await send({"type": "http.response.start", "status": status, "headers": raw})
    await send({"type": "http.response.body", "body": body})


async def _refuse_through_the_transport(app, scope, send) -> None:
    """Let the application answer an MCP request that has no valid token.

    The transport checks the token itself and refuses first, with its own
    status, header and body, so the answer is always the one it gives. It is
    shown an empty body and then a disconnect: no byte of the client's body is
    read. If a token became valid between this layer's check and the
    transport's, the transport sees an empty body and finds nothing to do.
    Anything that is not an error answer (below 400), a failure, or silence is
    replaced by a 401, so the request is never let through.
    """
    messages = [
        {"type": "http.request", "body": b"", "more_body": False},
        {"type": "http.disconnect"},
    ]

    async def empty_receive():
        return messages.pop(0) if len(messages) > 1 else messages[0]

    state = {"started": False, "replaced": False}

    async def refusing_send(message) -> None:
        if state["replaced"]:
            return
        if message["type"] == "http.response.start":
            if message["status"] < 400:
                state["replaced"] = True
                state["started"] = True
                await _respond(send, 401, "Authentication required")
                return
            state["started"] = True
            headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"connection"]
            headers.append((b"connection", b"close"))
            message = {**message, "headers": headers}
        elif not state["started"]:
            return
        await send(message)

    try:
        await app(scope, empty_receive, refusing_send)
    except Exception as exc:
        logger.warning("The MCP transport raised %s while refusing a request", type(exc).__name__)
    if not state["started"]:
        await _respond(send, 401, "Authentication required")


_TOKEN_REFUSALS = {
    TokenStatus.UNKNOWN: "Invalid or revoked token",
    TokenStatus.REVOKED: "Invalid or revoked token",
    TokenStatus.EXPIRED: "Token expired",
}
_MISSING = "Missing or invalid Authorization header"


class _ClosingBoundary:
    """Watches the pieces of a multipart body for the boundary that ends it.

    The parser does not report a missing end, so a body that stops early would
    otherwise be taken for the whole request. The end is read as the parser
    reads it: `--<boundary>--` at the very start of the body or directly after
    CR LF. Only the last few bytes are kept from one piece to the next.
    """

    def __init__(self, boundary: bytes) -> None:
        self._end = b"\r\n--" + boundary + b"--"
        # As if a line had just ended, so that an end at the very start counts.
        self._tail = b"\r\n"
        self.seen = False

    def feed(self, piece: bytes) -> None:
        if self.seen:
            return
        keep = len(self._end) - 1
        # The join with the piece before, then the piece itself, without a copy of it.
        if self._end in self._tail + piece[:keep] or self._end in piece:
            self.seen = True
        else:
            self._tail = (self._tail + piece[-keep:])[-keep:]


class _Body:
    """How much of one request's body has been read, and whether it is refused."""

    def __init__(self, limit: int, closing: _ClosingBoundary | None) -> None:
        self.limit = limit
        self.closing = closing
        self.seen = 0
        # The status and text to answer with, once the body is refused.
        self.refusal: tuple[int, str] | None = None
        # The application began its own answer, or this layer replaced it.
        self.app_started = False
        self.replaced = False


class RequestGuard:
    """Pure ASGI layer: see the module docstring."""

    def __init__(self, app, requests_per_minute: int, cors_origins_raw: str = "*") -> None:
        self.app = app
        self.limiter = RateLimiter(requests_per_minute)
        self._login_off = _LoginOffChecks(cors_origins_raw)
        self._lookups = asyncio.Semaphore(_LOOKUPS_AT_ONCE)

    async def _look_up(self, token: str) -> TokenLookup:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _LOOKUP_SECONDS
        try:
            await asyncio.wait_for(self._lookups.acquire(), _LOOKUP_SECONDS)
        except TimeoutError:
            # The same kind of error as the pool's, so it is answered the same way.
            raise PoolTimeout(f"no turn to look up within {_LOOKUP_SECONDS:.0f} seconds") from None
        try:
            # The pool is given the time that is left, and never none at all.
            return await look_up_token(token, timeout=max(deadline - loop.time(), 0.001))
        finally:
            self._lookups.release()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = _route_path(scope)

        if not auth_enabled() and not _is_mcp_path(path):
            refusal = self._login_off.refusal(scope)
            if refusal is not None:
                await _respond(send, *refusal)
                return

        token_applies = _token_applies(path)
        # A REST request without a valid token is refused whatever it carries.
        # MCP over HTTP is refused before its body is read, and a request that
        # has no body is left to the transport, which answers it as it always
        # has (its own 401, or a redirect to the canonical path).
        needs_token = token_applies and (not _is_mcp_path(path) or _may_carry_a_body(scope))

        lookup: TokenLookup | None = None
        presented = _bearer_token(scope) if token_applies else None
        if presented is not None and len(presented) <= _MAX_TOKEN_CHARS:
            try:
                lookup = await self._look_up(presented)
            except Exception as exc:
                await self._lookup_failed(send, exc)
                return
        valid = lookup is not None and lookup.is_valid

        if path not in _NOT_LIMITED and not _is_page(scope, path):
            key = f"token:{lookup.token_id}" if valid else f"address:{_client_address(scope)}"
            retry_after = self.limiter.hit(key)
            if retry_after is not None:
                await _respond(send, 429, "Rate limit exceeded", {"Retry-After": str(retry_after)})
                return

        if needs_token and not valid and _is_mcp_path(path):
            await _refuse_through_the_transport(self.app, scope, send)
            return

        if needs_token and not valid:
            detail = _MISSING if lookup is None else _TOKEN_REFUSALS[lookup.status]
            await _respond(send, 401, detail, {"WWW-Authenticate": "Bearer"})
            return

        await self._pass_on(scope, receive, send, path)

    async def _lookup_failed(self, send, exc: Exception) -> None:
        if isinstance(exc, psycopg.Error):
            logger.warning(
                "Token lookup could not reach the database: %s",
                exc,
                # Only with DEBUG: below it the record rules would name the error twice.
                exc_info=exc if logger.isEnabledFor(logging.DEBUG) else None,
            )
            await _respond(
                send,
                503,
                "Database temporarily unavailable. Please retry shortly.",
                {"Retry-After": "5"},
            )
            return
        logger.exception("Token lookup failed")
        await _respond(send, 500, "Internal server error. Check server logs.")

    async def _pass_on(self, scope, receive, send, path: str) -> None:
        limit = body_limit_for(path)
        too_large = f"Request body too large. The limit for this route is {limit // MIB} MB."

        declared = _first_header(scope, b"content-length")
        if declared is not None:
            if not (declared.isascii() and declared.isdigit()):
                await _respond(send, 400, "Invalid Content-Length header.")
                return
            if int(declared) > limit:
                await _respond(send, 413, too_large)
                return

        boundary = _upload_boundary(scope, path)
        if boundary is not None and len(boundary) > _MAX_BOUNDARY_BYTES:
            await _respond(send, 400, "Invalid multipart data.")
            return

        body = _Body(limit, None if boundary is None else _ClosingBoundary(boundary))

        async def counted_receive():
            if body.refusal:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                piece = message.get("body", b"")
                body.seen += len(piece)
                if body.seen > body.limit:
                    body.refusal = (413, too_large)
                elif body.closing is not None:
                    body.closing.feed(piece)
                    if not body.closing.seen and not message.get("more_body", False):
                        # The last piece is held back: the route must not start.
                        body.refusal = (400, _INCOMPLETE)
                if body.refusal:
                    return {"type": "http.disconnect"}
            return message

        async def counted_send(message) -> None:
            if body.replaced:
                return
            if body.refusal and not body.app_started:
                # The application is failing because its body stopped short.
                # Whatever it says, the answer is why the body was refused.
                if message["type"] == "http.response.start":
                    body.replaced = True
                    await _respond(send, *body.refusal)
                return
            if message["type"] == "http.response.start":
                body.app_started = True
            await send(message)

        try:
            await self.app(scope, counted_receive, counted_send)
        except Exception as exc:
            if not body.refusal:
                raise
            logger.warning(
                "The application raised %s after the request body was refused",
                type(exc).__name__,
            )
        if body.refusal and not body.app_started and not body.replaced:
            await _respond(send, *body.refusal)

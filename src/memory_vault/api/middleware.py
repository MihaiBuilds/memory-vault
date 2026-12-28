"""
The request id, and the answer to an error that nothing else handles.

Both are written against the ASGI interface itself, so that an answer which
fails after it has begun is not completed on the way out.

`RequestIDMiddleware` binds an id to each request via a contextvar so every
structlog record emitted during the request carries the same ID. The ID is also
returned as `X-Request-ID` so users can quote it in bug reports. If the client
sends `X-Request-ID`, we trust short reasonable values (<= 64 chars, ASCII
printable) and pass them through; otherwise generate one.

`ServerErrorResponder` sits inside the id and CORS layers, so that its 500
carries both of their headers.
"""

from __future__ import annotations

import logging
import re
import uuid

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse

from memory_vault.logging_config import mark_logged, request_id_var

logger = logging.getLogger(__name__)

_VALID_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


class RequestIDMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get("X-Request-ID", "")
        rid = incoming if _VALID_ID.fullmatch(incoming) else uuid.uuid4().hex

        async def send_with_id(message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Request-ID"] = rid
            await send(message)

        token = request_id_var.set(rid)
        try:
            await self.app(scope, receive, send_with_id)
        finally:
            request_id_var.reset(token)


def server_error_response() -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error. Check server logs."},
    )


class ServerErrorResponder:
    """Logs an unhandled error and answers 500.

    When the answer has already begun, the error is raised again, so that the
    server ends the answer as broken. A cancelled request is not an `Exception`
    and passes through.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def watched_send(message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, watched_send)
        except Exception as error:
            logger.exception("Unhandled error in request")
            mark_logged(error)
            if started:
                raise
            await server_error_response()(scope, receive, send)

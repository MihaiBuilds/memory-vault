"""
A 500 is an answer like any other: it has the request id and, for an allowed
page, the CORS header. An answer that fails after it has begun ends as an error.
"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from fastapi.responses import StreamingResponse
from starlette.routing import Route

from memory_vault.api.app import create_app
from memory_vault.logging_config import request_id_var

pytestmark = pytest.mark.asyncio


async def _fail(request):
    raise RuntimeError("something went wrong")


async def _fail_late(request):
    async def pieces():
        yield b"a first piece"
        raise RuntimeError("something went wrong")

    return StreamingResponse(pieces(), media_type="text/plain")


async def _cancel(request):
    raise asyncio.CancelledError


def _app():
    app = create_app()
    for path, endpoint in (("/boom", _fail), ("/late", _fail_late), ("/cancel", _cancel)):
        app.router.routes.insert(0, Route(path, endpoint))
    return app


async def _call(app, path: str, headers: dict[bytes, bytes], sent: list) -> None:
    """One GET straight through ASGI, so that header bytes arrive as written.

    Every message of the answer is added to `sent`, also when the call fails.
    """
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test"), *headers.items()],
        "client": ("127.0.0.1", 40000),
        "server": ("test", 80),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)


def _headers(sent: list) -> dict[str, str]:
    return {k.decode().lower(): v.decode() for k, v in sent[0]["headers"]}


class _Ids(logging.Handler):
    """Each record with a traceback, and the request id at the time it was made."""

    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.seen: list[tuple[str | None, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.exc_info:
            self.seen.append((request_id_var.get(), record.getMessage()))


@pytest.fixture
def logged():
    handler = _Ids()
    logging.getLogger().addHandler(handler)
    yield handler.seen
    logging.getLogger().removeHandler(handler)


async def _failing_get(app, headers: dict[bytes, bytes], path: str = "/boom") -> list:
    """The messages of an answer whose application failed."""
    sent: list = []
    try:
        await _call(app, path, headers, sent)
    except RuntimeError:
        pass
    return sent


class TestA500:
    async def test_it_carries_the_id_of_the_caller_and_so_does_the_log(self, logged):
        sent = await _failing_get(_app(), {b"x-request-id": b"mine-123"})

        assert sent[0]["status"] == 500
        assert _headers(sent)["x-request-id"] == "mine-123"
        body = b"".join(m.get("body", b"") for m in sent[1:])
        assert json.loads(body) == {"detail": "Internal server error. Check server logs."}
        assert {rid for rid, _ in logged} == {"mine-123"}

    async def test_an_allowed_page_gets_the_cors_header(self, monkeypatch):
        monkeypatch.setenv("API_CORS_ORIGINS", "http://a.test")
        app = _app()

        allowed = await _failing_get(app, {b"origin": b"http://a.test"})
        other = await _failing_get(app, {b"origin": b"http://b.test"})

        assert allowed[0]["status"] == 500 and other[0]["status"] == 500
        assert _headers(allowed)["access-control-allow-origin"] == "http://a.test"
        assert "access-control-allow-origin" not in _headers(other)

    async def test_a_cancelled_request_is_not_answered(self):
        sent: list = []

        with pytest.raises(asyncio.CancelledError):
            await _call(_app(), "/cancel", {}, sent)

        assert sent == []


class TestAnAnswerThatFailsAfterItBegan:
    async def test_it_ends_as_an_error_not_as_a_complete_answer(self, logged):
        sent: list = []

        with pytest.raises(RuntimeError):
            await _call(_app(), "/late", {b"x-request-id": b"late-1"}, sent)

        assert sent[0]["status"] == 200
        assert all(m.get("more_body") for m in sent[1:]), sent
        assert "late-1" in [rid for rid, _ in logged]


class TestTheIdOfTheCaller:
    async def test_an_id_with_a_line_break_at_its_end_is_replaced(self):
        sent: list = []

        await _call(_app(), "/api/health", {b"x-request-id": b"abc\n"}, sent)

        rid = _headers(sent)["x-request-id"]
        assert rid != "abc\n"
        assert len(rid) == 32

    @pytest.mark.parametrize(
        "method,path,token,body,status",
        [
            ("GET", "/api/spaces", True, None, 200),
            ("GET", "/api/spaces", False, None, 401),
            ("GET", "/api/chunks/00000000-0000-0000-0000-000000000000", True, None, 404),
            ("POST", "/api/search", True, {}, 422),
        ],
    )
    async def test_other_answers_carry_it_too(
        self, client, auth_headers, method, path, token, body, status
    ):
        r = await client.request(method, path, json=body, headers=auth_headers if token else {})

        assert r.status_code == status, r.text
        assert r.headers["X-Request-ID"]

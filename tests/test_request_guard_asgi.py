"""
The request layer, driven directly over the ASGI interface.

These cover what the HTTP-client tests cannot see: the exact edges of each body
limit, an answer that streams while the layer is in the path, and the client
going away while the application is waiting for it.
"""

from __future__ import annotations

import asyncio

import pytest

from memory_vault.api.deps import create_token
from memory_vault.api.request_guard import (
    BATCH_BODY_LIMIT,
    FILE_BODY_LIMIT,
    JSON_BODY_LIMIT,
    MIB,
    RequestGuard,
    body_limit_for,
)

TIMEOUT = 10


def _scope(path: str, headers: list[tuple[bytes, bytes]], method: str = "POST") -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 5000),
        "server": ("testserver", 80),
    }


class Wire:
    """A fake connection: the body the client sends and what the server sends back."""

    def __init__(self, pieces: list[bytes]) -> None:
        self._pieces = list(pieces)
        self.pulled = 0
        self.disconnect = asyncio.Event()
        self.sent: list[dict] = []
        self.sent_event = asyncio.Event()

    async def receive(self) -> dict:
        if self._pieces:
            piece = self._pieces.pop(0)
            self.pulled += len(piece)
            return {"type": "http.request", "body": piece, "more_body": bool(self._pieces)}
        await self.disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict) -> None:
        self.sent.append(message)
        self.sent_event.set()

    @property
    def status(self) -> int | None:
        for m in self.sent:
            if m["type"] == "http.response.start":
                return m["status"]
        return None


async def _read_everything_app(scope, receive, send):
    total = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise RuntimeError("the client went away")
        total += len(message.get("body", b""))
        if not message.get("more_body"):
            break
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": str(total).encode()})


def _headers(token: str, length: int | None) -> list[tuple[bytes, bytes]]:
    headers = [(b"authorization", f"Bearer {token}".encode())]
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    return headers


async def _run(guard, path, headers, pieces, method="POST"):
    wire = Wire(pieces)
    await asyncio.wait_for(guard(_scope(path, headers, method), wire.receive, wire.send), TIMEOUT)
    return wire


def _pieces(total: int) -> list[bytes]:
    block = b"x" * MIB
    out = [block] * (total // MIB)
    if total % MIB:
        out.append(b"x" * (total % MIB))
    return out


def test_the_limits_are_the_documented_ones():
    assert JSON_BODY_LIMIT == 16 * MIB
    assert FILE_BODY_LIMIT == 26 * MIB
    assert BATCH_BODY_LIMIT == 101 * MIB
    assert body_limit_for("/api/ingest/file") == FILE_BODY_LIMIT
    assert body_limit_for("/api/ingest/files") == BATCH_BODY_LIMIT
    assert body_limit_for("/api/search") == JSON_BODY_LIMIT
    assert body_limit_for("/api/mcp/http") == JSON_BODY_LIMIT


class TestTheEdgeOfEachLimit:
    @pytest.mark.parametrize(
        ("path", "limit"),
        [
            ("/api/search", JSON_BODY_LIMIT),
            ("/api/ingest/file", FILE_BODY_LIMIT),
            ("/api/ingest/files", BATCH_BODY_LIMIT),
        ],
    )
    @pytest.mark.parametrize("framing", ["length", "chunked"])
    async def test_a_body_of_exactly_the_limit_passes_and_one_byte_more_does_not(
        self, path, limit, framing
    ):
        token = await create_token("edge")
        guard = RequestGuard(_read_everything_app, requests_per_minute=1000)

        at_limit = await _run(
            guard, path, _headers(token, limit if framing == "length" else None), _pieces(limit)
        )
        over = await _run(
            guard,
            path,
            _headers(token, limit + 1 if framing == "length" else None),
            _pieces(limit + 1),
        )

        assert at_limit.status == 200
        assert at_limit.sent[-1]["body"] == str(limit).encode()
        assert over.status == 413
        if framing == "length":
            assert over.pulled == 0

    async def test_a_body_longer_than_its_declared_length_is_still_limited(self):
        token = await create_token("short-length")
        guard = RequestGuard(_read_everything_app, requests_per_minute=1000)

        wire = await _run(guard, "/api/search", _headers(token, 10), _pieces(JSON_BODY_LIMIT + MIB))

        assert wire.status == 413

    async def test_the_413_is_sent_once_and_the_connection_is_closed_after_it(self):
        token = await create_token("once")
        guard = RequestGuard(_read_everything_app, requests_per_minute=1000)

        wire = await _run(
            guard, "/api/search", _headers(token, None), _pieces(JSON_BODY_LIMIT + 3 * MIB)
        )

        starts = [m for m in wire.sent if m["type"] == "http.response.start"]
        assert len(starts) == 1
        assert (b"connection", b"close") in starts[0]["headers"]


class TestAnswersStillStream:
    async def test_each_piece_is_sent_before_the_application_makes_the_next(self):
        token = await create_token("stream")
        seen: list[bytes] = []
        gates = [asyncio.Event() for _ in range(3)]

        async def streaming_app(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            for i in range(3):
                await send(
                    {"type": "http.response.body", "body": b"piece%d" % i, "more_body": True}
                )
                await asyncio.wait_for(gates[i].wait(), TIMEOUT)
            await send({"type": "http.response.body", "body": b"", "more_body": False})

        wire = Wire([b"{}"])

        async def send(message):
            await wire.send(message)
            if message["type"] == "http.response.body" and message["body"]:
                seen.append(message["body"])
                gates[len(seen) - 1].set()

        guard = RequestGuard(streaming_app, requests_per_minute=1000)
        await asyncio.wait_for(
            guard(_scope("/api/chat/stream", _headers(token, 2)), wire.receive, send), TIMEOUT
        )

        assert seen == [b"piece0", b"piece1", b"piece2"]

    async def test_the_application_sees_the_client_leave_while_it_streams(self):
        token = await create_token("leaver")
        outcome: dict = {}

        async def waiting_app(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"first", "more_body": True})
            message = await receive()
            outcome["next"] = message["type"]

        wire = Wire([b"{}"])
        guard = RequestGuard(waiting_app, requests_per_minute=1000)
        task = asyncio.create_task(
            guard(_scope("/api/chat/stream", _headers(token, 2)), wire.receive, wire.send)
        )
        await asyncio.wait_for(wire.sent_event.wait(), TIMEOUT)
        await asyncio.sleep(0)
        assert "next" not in outcome, "the application should still be waiting"

        wire.disconnect.set()
        await asyncio.wait_for(task, TIMEOUT)

        assert outcome["next"] == "http.disconnect"

    async def test_an_answer_that_has_begun_is_not_replaced_by_a_late_413(self):
        """A body that overruns after the application began to answer stays out of its way."""
        token = await create_token("late")

        async def early_answer_app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok", "more_body": False})
            while (await receive())["type"] == "http.request":
                pass

        guard = RequestGuard(early_answer_app, requests_per_minute=1000)

        wire = await _run(
            guard, "/api/search", _headers(token, None), _pieces(JSON_BODY_LIMIT + 2 * MIB)
        )

        assert wire.status == 200


class TestWhichRequestsNeedATokenFirst:
    async def test_mcp_with_a_body_is_refused_unread_and_without_one_goes_to_the_transport(self):
        reached: list[str] = []

        async def transport(scope, receive, send):
            reached.append(scope["method"])
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        guard = RequestGuard(transport, requests_per_minute=1000)

        with_body = await _run(guard, "/api/mcp/http", [(b"content-length", b"5")], [b"hello"])
        chunked = await _run(guard, "/api/mcp/http", [(b"transfer-encoding", b"chunked")], [b"x"])
        no_body = await _run(guard, "/api/mcp/sse", [], [], method="GET")

        assert with_body.status == 401 and with_body.pulled == 0
        assert chunked.status == 401 and chunked.pulled == 0
        assert no_body.status == 204
        # The transport is asked to refuse the two with a body, and sees no body.
        assert reached == ["POST", "POST", "GET"]

    async def test_a_websocket_or_startup_message_passes_through(self):
        seen: list[str] = []

        async def app(scope, receive, send):
            seen.append(scope["type"])

        guard = RequestGuard(app, requests_per_minute=1000)

        await guard({"type": "lifespan"}, None, None)

        assert seen == ["lifespan"]


class TestTheDatabaseBeingDown:
    async def test_a_request_with_a_token_is_not_let_through_when_the_lookup_fails(
        self, monkeypatch
    ):
        import psycopg

        from memory_vault.api import request_guard

        async def broken(_token, timeout=None):
            raise psycopg.OperationalError("the database is away")

        monkeypatch.setattr(request_guard, "look_up_token", broken)
        reached: list[int] = []

        async def app(scope, receive, send):
            reached.append(1)

        guard = RequestGuard(app, requests_per_minute=1000)

        wire = await _run(guard, "/api/search", _headers("mv_" + "A" * 43, 2), [b"{}"])

        assert wire.status == 503
        assert reached == []
        assert (b"retry-after", b"5") in wire.sent[0]["headers"]


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


class TestPagesAndRootPath:
    async def test_pages_load_after_the_address_is_over_its_limit_and_the_api_does_not(self):
        guard = RequestGuard(_ok_app, requests_per_minute=2)
        for _ in range(2):
            await _run(guard, "/api/search", [], [], method="GET")
        over = await _run(guard, "/api/search", [], [], method="GET")

        pages = [
            await _run(guard, path, [], [], method=method)
            for method, path in (
                ("GET", "/"),
                ("HEAD", "/"),
                ("GET", "/index.html"),
                ("GET", "/assets/index-abc.js"),
                ("GET", "/memories/some-page"),
            )
        ]

        assert over.status == 429
        assert [p.status for p in pages] == [200] * 5

    async def test_a_root_path_that_is_only_a_string_prefix_of_api_is_not_stripped(self):
        guard = RequestGuard(_ok_app, requests_per_minute=1000)
        scope = _scope("/api/search", [], "GET")
        scope["root_path"] = "/ap"
        wire = Wire([])

        await asyncio.wait_for(guard(scope, wire.receive, wire.send), TIMEOUT)

        assert wire.status == 401, "/api/search still needs a token"

    async def test_a_root_path_at_a_slash_boundary_is_stripped(self):
        guard = RequestGuard(_ok_app, requests_per_minute=1000)
        scope = _scope("/prefix/api/search", [], "GET")
        scope["root_path"] = "/prefix"
        wire = Wire([])

        await asyncio.wait_for(guard(scope, wire.receive, wire.send), TIMEOUT)

        assert wire.status == 401


class TestAnOverrunIsLoggedByType:
    async def test_the_exception_type_is_logged_and_no_body_text(self, caplog):
        token = await create_token("log")

        async def failing_app(scope, receive, send):
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    raise ValueError("secret body text")

        guard = RequestGuard(failing_app, requests_per_minute=1000)

        with caplog.at_level("WARNING"):
            wire = await _run(
                guard, "/api/search", _headers(token, None), _pieces(JSON_BODY_LIMIT + 2 * MIB)
            )

        assert wire.status == 413
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "ValueError" in text
        assert "secret body text" not in text


class TestAnMcpRefusalIsAnsweredWithoutTheBody:
    async def test_the_application_is_shown_an_empty_body_and_then_a_disconnect(self):
        seen: list[dict] = []

        async def transport(scope, receive, send):
            seen.append(await receive())
            seen.append(await receive())
            await send({"type": "http.response.start", "status": 401, "headers": []})
            await send({"type": "http.response.body", "body": b"no"})

        guard = RequestGuard(transport, requests_per_minute=1000)

        wire = await _run(guard, "/api/mcp/http", [(b"content-length", b"5")], [b"hello"])

        assert wire.status == 401 and wire.pulled == 0
        assert seen == [
            {"type": "http.request", "body": b"", "more_body": False},
            {"type": "http.disconnect"},
        ]
        assert (b"connection", b"close") in wire.sent[0]["headers"]

    @pytest.mark.parametrize("status", [200, 202, 204, 307])
    async def test_an_answer_below_400_is_replaced_by_a_401(self, status):
        async def lenient(scope, receive, send):
            await send({"type": "http.response.start", "status": status, "headers": []})
            await send({"type": "http.response.body", "body": b"hello"})

        guard = RequestGuard(lenient, requests_per_minute=1000)

        wire = await _run(guard, "/api/mcp/http", [(b"content-length", b"5")], [b"hello"])

        assert wire.status == 401
        assert wire.pulled == 0
        assert [m["type"] for m in wire.sent] == ["http.response.start", "http.response.body"]

    async def test_an_application_that_fails_or_says_nothing_is_a_401(self):
        async def broken(scope, receive, send):
            raise RuntimeError("no")

        async def silent(scope, receive, send):
            return None

        for app in (broken, silent):
            guard = RequestGuard(app, requests_per_minute=1000)
            wire = await _run(guard, "/api/mcp/http", [(b"content-length", b"5")], [b"hello"])
            assert wire.status == 401
            assert wire.pulled == 0

    async def test_a_valid_token_reaches_the_application_with_its_real_body(self):
        token = await create_token("mcp-valid")
        got = []

        async def transport(scope, receive, send):
            got.append(await receive())
            await send({"type": "http.response.start", "status": 202, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        guard = RequestGuard(transport, requests_per_minute=1000)

        wire = await _run(guard, "/api/mcp/http", _headers(token, 5), [b"hello"])

        assert wire.status == 202
        assert got[0]["body"] == b"hello"

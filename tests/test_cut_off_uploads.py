"""
Uploads that end before they are complete.

A multipart body is complete when its closing boundary has arrived. Without it
both upload routes answer 400 and nothing is stored: not the files that did
arrive, and not the space they were meant for, which often comes last.
"""

from __future__ import annotations

import asyncio
import tempfile

import pytest

from memory_vault.api.deps import create_token
from memory_vault.api.request_guard import MIB, RequestGuard
from memory_vault.models.db import fetch_all

pytestmark = pytest.mark.asyncio

INCOMPLETE = "The upload ended before it was complete. Nothing was stored. Send it again."
BOUNDARY = "cutoffboundary"
SINGLE = "/api/ingest/file"
BATCH = "/api/ingest/files"
END = f"--{BOUNDARY}--\r\n".encode()


def _file(field: str, name: str, text: bytes, boundary: str = BOUNDARY) -> bytes:
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
        "Content-Type: text/markdown\r\n\r\n"
    )
    return head.encode() + text + b"\r\n"


def _space(name: str, boundary: str = BOUNDARY) -> bytes:
    head = f'--{boundary}\r\nContent-Disposition: form-data; name="space"\r\n\r\n'
    return head.encode() + name.encode() + b"\r\n"


def _note(word: str) -> bytes:
    return f"# Note\n\nThe {word} note.".encode()


def _through(body: bytes, marker: bytes, extra: int = 0) -> bytes:
    """`body` cut right after `marker` and `extra` more bytes."""
    return body[: body.index(marker) + len(marker) + extra]


def _batch_cuts() -> dict[str, bytes]:
    one = _file("files", "one.md", _note("first"))
    two = _file("files", "two.md", _note("second"))
    three = _file("files", "three.md", _note("third"))
    pair = one + two + _space("cut-batch") + END
    trio = one + two + three + _space("cut-batch") + END
    return {
        "two files, inside the second": _through(pair, b"The sec"),
        "three files, inside the second": _through(trio, b"The sec"),
        "three files, inside the last": _through(trio, b"The thi"),
        "two files, inside the headers of the second": _through(pair, b'filename="two'),
        "three files, inside the headers of the second": _through(trio, b'filename="two'),
        "two files, between them": one,
        "three files, between two": one + two,
    }


def _one_file_cuts(field: str) -> dict[str, bytes]:
    one = _file(field, "one.md", _note("first"))
    space = _space("cut-one")
    whole = one + space + END
    after_lf = _file(field, "one.md", f"Text.\n--{BOUNDARY}--\nMore text.".encode())
    return {
        "inside the value of space": _through(whole, b"cut-o"),
        "inside the headers of space": _through(one + space, b'name="sp'),
        "right after the file": one,
        "before the closing boundary": one + space,
        "with only the last hyphen missing": one + space + f"--{BOUNDARY}-".encode(),
        "no space, inside the file": _through(one, b"The fi"),
        "the end after a line feed only": _through(after_lf, b"More te"),
    }


CUTS = [(BATCH, name, body) for name, body in _batch_cuts().items()]
CUTS += [(SINGLE, name, body) for name, body in _one_file_cuts("file").items()]
CUTS += [(BATCH, name, body) for name, body in _one_file_cuts("files").items()]


def _content_type(boundary: str = BOUNDARY) -> str:
    return f"multipart/form-data; boundary={boundary}"


async def _in_pieces(body: bytes, size: int):
    for start in range(0, len(body), size):
        yield body[start : start + size]


async def _post(
    client,
    headers,
    path: str,
    body: bytes,
    framing: str = "length",
    content_type: str | None = None,
    piece: int = 64,
):
    sent = {**headers, "Content-Type": content_type or _content_type()}
    content = body if framing == "length" else _in_pieces(body, piece)
    return await client.post(path, content=content, headers=sent)


async def _stored() -> list[tuple[str, str, str]]:
    """(space, source file, content) of every memory there is."""
    rows = await fetch_all(
        """SELECT ms.name AS space, c.metadata->>'source_file' AS sf, c.content
           FROM chunks c JOIN memory_spaces ms ON ms.id = c.space_id
           ORDER BY ms.name, sf, c.content"""
    )
    return [(r["space"], r["sf"], r["content"]) for r in rows]


async def _spaces() -> set[str]:
    return {r["name"] for r in await fetch_all("SELECT name FROM memory_spaces")}


class TestACutOffUploadIsRefused:
    @pytest.mark.parametrize("framing", ["length", "chunked"])
    @pytest.mark.parametrize(
        ("path", "body"),
        [(path, body) for path, _, body in CUTS],
        ids=[f"{path.rsplit('/', 1)[1]}-{name}" for path, name, _ in CUTS],
    )
    async def test_nothing_of_it_is_stored(
        self, client, auth_headers, monkeypatch, tmp_path, path, body, framing
    ):
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        spaces = await _spaces()

        r = await _post(client, auth_headers, path, body, framing)

        assert (r.status_code, r.json()) == (400, {"detail": INCOMPLETE})
        assert r.headers["x-request-id"]
        assert await _stored() == []
        assert await _spaces() == spaces
        assert list(tmp_path.iterdir()) == []

    async def test_an_allowed_page_can_read_the_answer(self, client, auth_headers):
        body = _file("file", "one.md", _note("first"))

        r = await _post(client, {**auth_headers, "Origin": "http://a.test"}, SINGLE, body)

        assert r.status_code == 400
        assert r.headers["access-control-allow-origin"] == "*"


class TestACompleteUploadIsStoredAsBefore:
    @pytest.mark.parametrize("framing", ["length", "chunked"])
    @pytest.mark.parametrize("order", ["space first", "space last"])
    async def test_both_routes_with_a_space(self, client, auth_headers, framing, order):
        for path, field, name in ((SINGLE, "file", "one.md"), (BATCH, "files", "two.md")):
            parts = [_file(field, name, _note(name)), _space("whole-space")]
            if order == "space first":
                parts.reverse()

            r = await _post(client, auth_headers, path, b"".join(parts) + END, framing)

            assert r.status_code == 200, r.text
        assert [(s, f) for s, f, _ in await _stored()] == [
            ("whole-space", "one.md"),
            ("whole-space", "two.md"),
        ]

    async def test_without_a_space_it_goes_to_default(self, client, auth_headers):
        body = _file("file", "one.md", _note("first")) + END

        r = await _post(client, auth_headers, SINGLE, body)

        assert r.status_code == 200, r.text
        assert await _stored() == [("default", "one.md", "The first note.")]

    @pytest.mark.parametrize(
        ("ending", "piece"),
        [
            (f"--{BOUNDARY}--".encode(), 64),
            (END + b"Text after the end.", 64),
            (END, 1),
        ],
        ids=["no line break after the end", "text after the end", "pieces of one byte"],
    )
    async def test_what_else_counts_as_complete(self, client, auth_headers, ending, piece):
        body = _file("file", "one.md", _note("first")) + _space("whole-end") + ending

        r = await _post(client, auth_headers, SINGLE, body, "chunked", piece=piece)

        assert r.status_code == 200, r.text
        assert await _stored() == [("whole-end", "one.md", "The first note.")]

    async def test_a_boundary_in_quotes(self, client, auth_headers):
        body = _file("file", "one.md", _note("first")) + END

        r = await _post(
            client,
            auth_headers,
            SINGLE,
            body,
            content_type=f'multipart/form-data; boundary="{BOUNDARY}"',
        )

        assert r.status_code == 200, r.text

    @pytest.mark.parametrize(
        "text",
        [f"In a line: --{BOUNDARY}-- and on.", f"Text.\n--{BOUNDARY}--\nMore text."],
        ids=["in the middle of a line", "after a line feed only"],
    )
    async def test_a_file_that_holds_the_boundary_is_stored_unchanged(
        self, client, auth_headers, text
    ):
        body = _file("file", "one.md", text.encode()) + _space("whole-text") + END

        r = await _post(client, auth_headers, SINGLE, body)

        assert r.status_code == 200, r.text
        assert await _stored() == [("whole-text", "one.md", text)]

    async def test_a_boundary_of_256_bytes(self, client, auth_headers):
        boundary = "b" * 256
        body = _file("file", "one.md", _note("first"), boundary) + f"--{boundary}--\r\n".encode()

        r = await _post(client, auth_headers, SINGLE, body, content_type=_content_type(boundary))

        assert r.status_code == 200, r.text

    async def test_no_boundary_in_the_header_is_refused_as_before(self, client, auth_headers):
        body = _file("file", "one.md", _note("first")) + END

        r = await _post(client, auth_headers, SINGLE, body, content_type="multipart/form-data")

        assert (r.status_code, r.json()) == (400, {"detail": "Missing boundary in multipart."})


class TestSendingAgain:
    async def test_after_a_cut_the_whole_batch_stores_every_file_once(self, client, auth_headers):
        one = _file("files", "one.md", _note("first"))
        two = _file("files", "two.md", _note("second"))
        whole = one + two + _space("again") + END

        cut = await _post(client, auth_headers, BATCH, _through(whole, b"The sec"))
        first = await _post(client, auth_headers, BATCH, whole)
        second = await _post(client, auth_headers, BATCH, whole)

        assert cut.status_code == 400
        assert (first.json()["files_succeeded"], first.json()["files_unchanged"]) == (2, 0)
        assert (second.json()["files_succeeded"], second.json()["files_unchanged"]) == (0, 2)
        assert [(s, f) for s, f, _ in await _stored()] == [
            ("again", "one.md"),
            ("again", "two.md"),
        ]


class _Client:
    """The client's side of one request, and what the application was given."""

    def __init__(self, pieces: list[bytes]) -> None:
        self._pieces = list(pieces)
        self.sent: list[dict] = []
        self.given: list[dict] = []

    async def receive(self) -> dict:
        if not self._pieces:
            return {"type": "http.disconnect"}
        piece = self._pieces.pop(0)
        return {"type": "http.request", "body": piece, "more_body": bool(self._pieces)}

    async def send(self, message: dict) -> None:
        self.sent.append(message)

    async def app(self, scope, receive, send) -> None:
        while True:
            message = await receive()
            self.given.append(message)
            if message["type"] == "http.disconnect":
                return
            if not message["more_body"]:
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    @property
    def status(self) -> int:
        return next(m["status"] for m in self.sent if m["type"] == "http.response.start")

    @property
    def body_given(self) -> bytes:
        return b"".join(m.get("body", b"") for m in self.given)

    @property
    def complete(self) -> bool:
        return any(m["type"] == "http.request" and not m["more_body"] for m in self.given)


async def _guarded(
    pieces: list[bytes],
    content_type: str | None = None,
    path: str = SINGLE,
    method: str = "POST",
) -> _Client:
    token = await create_token("guarded")
    wire = _Client(pieces)
    guard = RequestGuard(wire.app, requests_per_minute=100000)
    scope = {
        "type": "http",
        "scheme": "http",
        "method": method,
        "path": path,
        "root_path": "",
        "headers": [
            (b"authorization", f"Bearer {token}".encode()),
            (b"content-type", (content_type or _content_type()).encode()),
        ],
        "client": ("127.0.0.1", 5000),
    }
    await asyncio.wait_for(guard(scope, wire.receive, wire.send), 10)
    return wire


class TestWhatTheRouteIsGiven:
    async def test_the_last_piece_of_a_cut_off_body_is_held_back(self):
        wire = await _guarded([b"--cutoffboundary\r\n", b"some ", b"more"])

        assert wire.body_given == b"--cutoffboundary\r\nsome "
        assert wire.given[-1] == {"type": "http.disconnect"}
        assert not wire.complete
        assert wire.status == 400

    async def test_the_end_is_found_however_it_is_split(self):
        body = _file("file", "one.md", b"text") + f"--{BOUNDARY}--".encode()
        for at in range(1, len(body)):
            wire = await _guarded([body[:at], body[at:]])

            assert (wire.status, wire.body_given) == (200, body), f"split at {at}"

    async def test_the_end_is_found_in_single_bytes_with_an_empty_last_piece(self):
        body = _file("file", "one.md", b"text") + END
        pieces = [body[i : i + 1] for i in range(len(body))] + [b""]

        wire = await _guarded(pieces)

        assert (wire.status, wire.body_given) == (200, body)

    async def test_the_end_at_the_very_start_counts(self):
        wire = await _guarded([f"--{BOUNDARY}--\r\n".encode()])

        assert wire.status == 200

    @pytest.mark.parametrize(
        "body",
        [
            f"\n--{BOUNDARY}--".encode(),
            f"x--{BOUNDARY}--".encode(),
            f"text\n--{BOUNDARY}--\r\n".encode(),
            f"text\r--{BOUNDARY}--\r\n".encode(),
            f"--{BOUNDARY}\r\n".encode(),
            b"",
        ],
        ids=["after LF at the start", "mid line", "after LF", "after CR", "no end", "empty"],
    )
    async def test_what_is_not_the_end(self, body):
        wire = await _guarded([body])

        assert wire.status == 400

    async def test_the_header_is_read_without_regard_to_case(self):
        wire = await _guarded([b"cut"], content_type=f"Multipart/Form-Data; Boundary={BOUNDARY}")

        assert wire.status == 400

    async def test_a_boundary_of_257_bytes_never_reaches_the_route(self):
        wire = await _guarded([b"anything"], content_type=_content_type("b" * 257))

        assert wire.status == 400
        assert wire.given == []

    @pytest.mark.parametrize(
        ("path", "method", "content_type"),
        [
            ("/api/search", "POST", None),
            (SINGLE, "GET", None),
            (SINGLE, "POST", "application/x-www-form-urlencoded"),
            (SINGLE, "POST", "multipart/form-data"),
        ],
        ids=["another route", "another method", "another type", "no boundary"],
    )
    async def test_other_requests_are_passed_on_as_they_are(self, path, method, content_type):
        wire = await _guarded([b"no end"], content_type=content_type, path=path, method=method)

        assert (wire.status, wire.body_given) == (200, b"no end")

    async def test_a_body_over_the_limit_is_still_too_large(self):
        pieces = [b"x" * MIB] * 27

        wire = await _guarded(pieces)

        assert wire.status == 413
        assert not wire.complete

    async def test_a_client_that_leaves_is_passed_on_as_before(self):
        class Leaves(_Client):
            async def receive(self) -> dict:
                if not self.given:
                    return {"type": "http.request", "body": b"half", "more_body": True}
                return {"type": "http.disconnect"}

        token = await create_token("leaves")
        wire = Leaves([])
        guard = RequestGuard(wire.app, requests_per_minute=100000)
        scope = {
            "type": "http",
            "scheme": "http",
            "method": "POST",
            "path": SINGLE,
            "root_path": "",
            "headers": [
                (b"authorization", f"Bearer {token}".encode()),
                (b"content-type", _content_type().encode()),
            ],
            "client": ("127.0.0.1", 5000),
        }

        await asyncio.wait_for(guard(scope, wire.receive, wire.send), 10)

        assert wire.sent == []
        assert wire.given[-1] == {"type": "http.disconnect"}

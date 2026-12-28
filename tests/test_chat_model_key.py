"""
A model key that can't go into a request header is refused at entry.

The fake model server accepts the connection, so an ordinary key reaches it.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from memory_vault import input_checks
from memory_vault.api.routers import chat as chat_router

KEY = "SECRET-KEY-7f3a"
ROUTES = ["/api/chat", "/api/chat/stream"]
BAD_KEYS = {
    "line break at the end": KEY + "\n",
    "space at the end": KEY + " ",
    "space at the start": " " + KEY,
    "space inside": KEY + " x",
    "tab": KEY + "\t",
    "control character": KEY + "\x01",
    "delete character": KEY + "\x7f",
    "not ASCII": KEY + "\u00e9",
}


class _FakeModel(BaseHTTPRequestHandler):
    seen: list[str] = []
    authorization: list[str | None] = []

    def log_message(self, *args):
        pass

    def _send(self, body: str) -> None:
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.seen.append(self.path)
        self._send(json.dumps({"data": [{"id": "fake"}]}))

    def do_POST(self):
        self.seen.append(self.path)
        self.authorization.append(self.headers.get("Authorization"))
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self._send(json.dumps({"output": [{"type": "message", "content": "an answer"}]}))


@pytest.fixture
def model() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _FakeModel.seen = []
    _FakeModel.authorization = []
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
async def memory(client, auth_headers):
    r = await client.post(
        "/api/ingest/text", headers=auth_headers, json={"text": "Ada Lovelace wrote notes."}
    )
    assert r.status_code == 200


def _written(caplog) -> str:
    """Every log record as a handler writes it, tracebacks included."""
    formatter = logging.Formatter()
    return "\n".join(formatter.format(record) for record in caplog.records)


@pytest.mark.parametrize("path", ROUTES)
@pytest.mark.parametrize("key", BAD_KEYS.values(), ids=BAD_KEYS.keys())
async def test_it_is_refused_and_written_nowhere(
    client, auth_headers, model, memory, monkeypatch, caplog, path, key
):
    searched = []
    real_search = chat_router.hybrid_search

    async def _noting(*args, **kwargs):
        searched.append(1)
        return await real_search(*args, **kwargs)

    monkeypatch.setattr(chat_router, "hybrid_search", _noting)
    caplog.set_level(logging.DEBUG)

    r = await client.post(
        path,
        headers=auth_headers,
        json={"question": "Who wrote notes?", "llm_url": model, "llm_api_key": key},
    )

    assert KEY not in r.text
    assert KEY not in _written(caplog)
    assert r.status_code == 422, r.text
    assert [e["loc"] for e in r.json()["detail"]] == [["body", "llm_api_key"]]
    assert searched == []
    assert _FakeModel.seen == []


@pytest.mark.parametrize("path", ROUTES)
async def test_an_ordinary_key_still_reaches_the_model(client, auth_headers, model, memory, path):
    r = await client.post(
        path,
        headers=auth_headers,
        json={"question": "Who wrote notes?", "llm_url": model, "llm_api_key": "sk-Ab1._~+/=-"},
    )

    assert r.status_code == 200
    assert "/v1/models" in _FakeModel.seen


@pytest.mark.parametrize("path", ROUTES)
async def test_a_key_of_4096_characters_is_sent_whole(client, auth_headers, model, memory, path):
    r = await client.post(
        path,
        headers=auth_headers,
        json={"question": "Who wrote notes?", "llm_url": model, "llm_api_key": "k" * 4096},
    )

    assert r.status_code == 200, r.text
    assert _FakeModel.authorization == ["Bearer " + "k" * 4096]


@pytest.mark.parametrize("path", ROUTES)
async def test_a_key_of_4097_characters_is_refused(
    client, auth_headers, model, memory, monkeypatch, caplog, path
):
    read = []

    def _noting(field, value):
        if field == "llm_api_key":
            read.append(field)

    monkeypatch.setattr(input_checks, "half_a_character", _noting)
    monkeypatch.setattr(input_checks, "unsendable_key", _noting)
    caplog.set_level(logging.DEBUG)

    r = await client.post(
        path,
        headers=auth_headers,
        json={"question": "Who wrote notes?", "llm_url": model, "llm_api_key": "k" * 4097},
    )

    assert r.status_code == 422, r.text
    [error] = r.json()["detail"]
    assert error["loc"] == ["body", "llm_api_key"]
    assert error["msg"] == "String should have at most 4096 characters"
    assert "k" * 20 not in r.text
    assert "k" * 20 not in _written(caplog)
    assert read == []
    assert _FakeModel.seen == []

"""
The model server's address: what is accepted, and that it is never repeated.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from memory_vault.api.routers import chat
from memory_vault.logging_config import configure_logging

CHAT_ROUTES = ["/api/chat", "/api/chat/stream"]


class TestWhatIsRefused:
    @pytest.mark.parametrize("route", CHAT_ROUTES)
    @pytest.mark.parametrize(
        "address",
        [
            "http://user:secretmark@localhost:1234",
            "http://@localhost:1234",
            "http://localhost:1234?",
            "http://localhost:1234?key=secretmark",
            "http://localhost:1234#secretmark",
            "http://localhost:1234\\secretmark",
            "http://local host:1234",
            "http://localhost:1234\n",
            "http://localhost:1234\x01",
            "http://localhost:1234\x7f",
            "http://localhost:1234\u00a0",
            "http://secretmark/" + "a" * 2_048,
        ],
    )
    async def test_it_is_refused_before_any_search(
        self, client, auth_headers, monkeypatch, route, address
    ):
        async def no_search(*_args, **_kwargs):
            raise AssertionError("searched")

        monkeypatch.setattr(chat, "hybrid_search", no_search)

        r = await client.post(
            route, headers=auth_headers, json={"question": "hi", "llm_url": address}
        )

        assert r.status_code == 422
        (error,) = r.json()["detail"]
        assert error["loc"] == ["body", "llm_url"]
        assert error["input"] is None
        assert "secretmark" not in r.text and "localhost" not in r.text

    async def test_an_address_of_the_longest_length_is_accepted(self, client, auth_headers):
        address = "http://localhost:1/" + "a" * (2_048 - 19)

        r = await client.post(
            "/api/chat", headers=auth_headers, json={"question": "hi", "llm_url": address}
        )

        assert r.status_code == 200


class _Model(BaseHTTPRequestHandler):
    status = 200
    error = ""
    models = {"data": [{"id": "small-model"}]}
    asked_for: list = []  # the model named in each call

    def log_message(self, *args):
        pass

    def _send(self, status: int, body: str, location: str | None = None) -> None:
        data = body.encode()
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(200, json.dumps(self.models))

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        self.asked_for.append(body.get("model"))
        here = "http://{}:{}".format(*self.server.server_address)
        if self.status == 302:
            self._send(302, "", location=f"{here}/elsewheremark")
        elif self.status != 200:
            self._send(self.status, "{}")
        elif not body.get("stream"):
            self._send(200, json.dumps({"output": [{"type": "message", "content": "fine"}]}))
        else:
            events = [{"type": "message.delta", "content": "fine"}]
            if self.error:
                words = self.error.format(here=here, netloc=here[7:].upper())
                events.append({"type": "error", "error": words})
            self._send(200, "".join(f"data: {json.dumps(e)}\n\n" for e in events))


@pytest.fixture
def model() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    try:
        yield f"{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=1)
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(name)s %(message)s"))

    def emit(self, record):
        self.lines.append(self.format(record))


@pytest.fixture(params=["INFO", "DEBUG", "DEBUG, no log file"])
def log_lines(request, monkeypatch, tmp_path):
    """Every line of a process that set up its logging the way the app does."""
    root = logging.getLogger()
    named = [logging.getLogger(n) for n in ("httpx", "httpcore", "urllib3", "asyncio")]
    before = (root.handlers[:], root.level, [n.level for n in named])
    for logger in named:
        logger.setLevel(logging.NOTSET)
    monkeypatch.setenv("LOG_LEVEL", request.param.split(",")[0])
    # A folder cannot be opened as a log file.
    log_file = tmp_path if "no log file" in request.param else tmp_path / "app.jsonl"
    monkeypatch.setenv("LOG_FILE", str(log_file))
    configure_logging()
    lines = _Lines()
    root.addHandler(lines)
    yield lines.lines
    for handler in root.handlers:
        if handler not in before[0]:
            handler.close()
    # pytest puts its own handlers there for each part of a test, and takes them away.
    root.handlers[:] = [h for h in before[0] if not type(h).__module__.startswith("_pytest")]
    root.setLevel(before[1])
    for logger, level in zip(named, before[2], strict=True):
        logger.setLevel(level)


@pytest.fixture
async def memory(client, auth_headers):
    r = await client.post(
        "/api/ingest/text", headers=auth_headers, json={"text": "Ada Lovelace wrote notes."}
    )
    assert r.status_code == 200


async def _ask(client, auth_headers, route: str, address: str) -> str:
    r = await client.post(
        route, headers=auth_headers, json={"question": "Ada notes?", "llm_url": address}
    )
    assert r.status_code == 200
    return r.text


def _nowhere(*marks: str, said: str, lines: list[str]) -> None:
    everything = (said + "\n" + "\n".join(lines)).lower()
    for mark in marks:
        assert mark.lower() not in everything


@pytest.mark.usefixtures("memory")
@pytest.mark.parametrize("route", CHAT_ROUTES)
class TestNeverRepeated:
    @pytest.mark.parametrize("status", [200, 401, 500, 302])
    async def test_an_answering_server(
        self, client, auth_headers, model, log_lines, monkeypatch, route, status
    ):
        monkeypatch.setattr(_Model, "status", status)

        said = await _ask(client, auth_headers, route, f"http://{model}/pathmark")

        _nowhere(model, "pathmark", "elsewheremark", said=said, lines=log_lines)
        if status != 200:
            assert f"{status}" in said

    @pytest.mark.parametrize(
        "address",
        [
            "http://hostmark.invalid:4321/pathmark",
            "http://hostmark.invalid:99999999/pathmark",
            "http://hostmark..invalid/pathmark",
            "http://xn--hostmark-.invalid/pathmark",
            "http://[hostmark]/pathmark",
            "http://hostmark:port/pathmark",
        ],
    )
    async def test_a_server_that_cannot_be_reached(
        self, client, auth_headers, log_lines, route, address
    ):
        said = await _ask(client, auth_headers, route, address)

        _nowhere("hostmark", "pathmark", "99999999", ":4321", said=said, lines=log_lines)
        assert "LLM" in said

    async def test_no_connection_says_what_to_do(self, client, auth_headers, log_lines, route):
        said = await _ask(client, auth_headers, route, "http://127.0.0.1:1")

        assert "Cannot connect to local LLM. Make sure" in said
        _nowhere("127.0.0.1", said=said, lines=log_lines)


@pytest.mark.usefixtures("memory")
class TestTheModelServersOwnWords:
    async def test_its_address_is_hidden_and_the_rest_stays(
        self, client, auth_headers, model, log_lines, monkeypatch
    ):
        monkeypatch.setattr(_Model, "error", "http down at {here}/api, also {netloc}")

        said = await _ask(client, auth_headers, "/api/chat/stream", f"http://{model}")

        assert "The model reported an error: http down at ***/api, also ***" in said
        _nowhere(model, said=said, lines=log_lines)


_THE_ADDRESS = object()  # stands for a list that holds the server's own address
_NOT_A_NAME = [7, None, ["x"], {"name": "x"}, "", _THE_ADDRESS]
_NOT_A_NAME_IDS = ["number", "null", "list", "object", "empty", "the address in a list"]


def _listing(model_id: object, address: str) -> dict:
    return {"data": [{"id": [f"http://{address}"] if model_id is _THE_ADDRESS else model_id}]}


@pytest.mark.usefixtures("memory")
@pytest.mark.parametrize("route", CHAT_ROUTES)
@pytest.mark.parametrize("model_id", _NOT_A_NAME, ids=_NOT_A_NAME_IDS)
class TestAModelIdThatIsNotText:
    @pytest.mark.parametrize("log_lines", ["DEBUG"], indirect=True)
    @pytest.mark.parametrize("status", [401, 500, 302])
    async def test_a_failed_call_does_not_repeat_the_address(
        self, client, auth_headers, model, log_lines, monkeypatch, route, model_id, status
    ):
        monkeypatch.setattr(_Model, "models", _listing(model_id, model))
        monkeypatch.setattr(_Model, "status", status)

        said = await _ask(client, auth_headers, route, f"http://{model}/pathmark")

        _nowhere(model, "pathmark", "elsewheremark", said=said, lines=log_lines)
        assert f"{status}" in said

    async def test_the_default_name_is_used(
        self, client, auth_headers, model, monkeypatch, route, model_id
    ):
        monkeypatch.setattr(_Model, "models", _listing(model_id, model))
        monkeypatch.setattr(_Model, "asked_for", [])

        said = await _ask(client, auth_headers, route, f"http://{model}")

        assert _Model.asked_for == ["default"]
        assert "fine" in said

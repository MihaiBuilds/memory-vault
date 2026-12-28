"""
What the chat stream sends when the model gives no answer or reports an error.

A small model server answers on its own thread with the lines each test sets.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

NO_TEXT = "The model returned no text. Make sure a model is loaded in LM Studio."
ONLY_REASONING = (
    "The model sent only its reasoning, no answer. Try a non-thinking model (Qwen2.5, Llama 3)."
)
CRASHED = "The model reported an error: Model crashed"
KEY = "made-up-model-key"
ROUTES = ["native", "compat"]


class _Model(BaseHTTPRequestHandler):
    route = "native"
    events: list[dict] = []

    def log_message(self, *args):
        pass

    def _send(self, status: int, body: str) -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(200, json.dumps({"data": [{"id": "small-model"}]}))

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/api/v1/chat" and self.route == "compat":
            self._send(400, "{}")
            return
        lines = "".join(f"data: {json.dumps(event)}\n\n" for event in self.events)
        if self.route == "compat":
            lines += "data: [DONE]\n\n"
        self._send(200, lines)


@pytest.fixture
def model() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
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


def _delta(route: str, text: str) -> dict:
    if route == "native":
        return {"type": "message.delta", "content": text}
    return {"choices": [{"delta": {"content": text}}]}


def _error(route: str, error: object) -> list[dict]:
    if route == "native":
        return [{"type": "error", "error": error}, {"type": "chat.end"}]
    return [{"error": error}]


@pytest.fixture
def ask(client, auth_headers, model, memory, monkeypatch):
    async def _ask(route: str, events: list[dict], **fields) -> tuple[str, list[dict]]:
        monkeypatch.setattr(_Model, "route", route)
        monkeypatch.setattr(_Model, "events", events)
        r = await client.post(
            "/api/chat/stream",
            headers=auth_headers,
            json={"question": "Who wrote notes?", "llm_url": model, **fields},
        )
        assert r.status_code == 200
        sent = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
        assert sent[0]["type"] == "sources"
        return r.text, sent[1:]

    return _ask


@pytest.mark.parametrize("route", ROUTES)
async def test_an_answer_ends_with_done(ask, route):
    _, sent = await ask(route, [_delta(route, "Ada did.")])

    assert [e["type"] for e in sent] == ["delta", "done"]


@pytest.mark.parametrize("route", ROUTES)
async def test_no_text_is_an_error(ask, route):
    _, sent = await ask(route, [])

    assert sent == [{"type": "error", "message": NO_TEXT}]


@pytest.mark.parametrize("route", ROUTES)
async def test_only_white_space_is_an_error(ask, route):
    _, sent = await ask(route, [_delta(route, " \n"), _delta(route, "\t")])

    assert sent[-1] == {"type": "error", "message": NO_TEXT}
    assert "done" not in [e["type"] for e in sent]


@pytest.mark.parametrize("route", ROUTES)
async def test_the_model_error_is_passed_on(ask, route):
    _, sent = await ask(route, _error(route, {"type": "x", "message": "Model crashed"}))

    assert sent == [{"type": "error", "message": CRASHED}]


@pytest.mark.parametrize("route", ROUTES)
async def test_an_error_after_text_keeps_the_text(ask, route):
    events = [_delta(route, "Half an answer"), *_error(route, {"message": "Model crashed"})]

    _, sent = await ask(route, events)

    assert sent == [
        {"type": "delta", "text": "Half an answer"},
        {"type": "error", "message": CRASHED},
    ]


@pytest.mark.parametrize("route", ROUTES)
async def test_an_error_given_as_plain_text_is_passed_on(ask, route):
    _, sent = await ask(route, _error(route, "Model crashed"))

    assert sent == [{"type": "error", "message": CRASHED}]


@pytest.mark.parametrize("error", [{"type": "x"}, {"message": "  "}, {"message": 5}])
@pytest.mark.parametrize("route", ROUTES)
async def test_an_error_without_words(ask, route, error):
    _, sent = await ask(route, _error(route, error))

    assert sent == [{"type": "error", "message": "The model reported an error."}]


@pytest.mark.parametrize("route", ROUTES)
async def test_the_error_words_are_cut_at_300_characters(ask, route):
    _, sent = await ask(route, _error(route, {"message": "a" * 299 + "bcd"}))

    assert sent[0]["message"] == "The model reported an error: " + "a" * 299 + "b"


@pytest.mark.parametrize("before", [0, 20, 290, 299])
@pytest.mark.parametrize("route", ROUTES)
async def test_the_model_key_is_replaced_in_the_error_words(ask, route, before):
    words = "a" * before + f"Bearer {KEY} and {KEY} again"

    text, sent = await ask(route, _error(route, {"message": words}), llm_api_key=KEY)

    shown = ("a" * before + "Bearer *** and *** again")[:300]
    assert sent[0]["message"] == f"The model reported an error: {shown}"
    assert KEY[:5] not in text


@pytest.mark.parametrize(
    "pieces",
    [
        ["<think>", "Some reasoning.", "</think>"],
        ["<think>", "Some reasoning."],
        ["<thi", "nk>Some reasoning.</think>", "\n\n"],
    ],
    ids=["closed", "cut off", "split, then white space"],
)
async def test_only_reasoning_has_its_own_message(ask, pieces):
    text, sent = await ask("compat", [_delta("compat", piece) for piece in pieces])

    assert sent[-1] == {"type": "error", "message": ONLY_REASONING}
    assert "done" not in [e["type"] for e in sent]
    assert "Some reasoning" not in text


async def test_reasoning_followed_by_an_answer_ends_with_done(ask):
    events = [_delta("compat", "<think>Some reasoning.</think>Ada did.")]

    _, sent = await ask("compat", events)

    assert [e["type"] for e in sent] == ["delta", "done"]


async def test_an_error_after_reasoning_is_the_model_error(ask):
    events = [_delta("compat", "<think>Some"), *_error("compat", {"message": "Model crashed"})]

    _, sent = await ask("compat", events)

    assert sent == [{"type": "error", "message": CRASHED}]


def _reasoning(route: str, field: str, value: object) -> dict:
    """One piece of reasoning sent apart from the answer text."""
    if route == "native":
        return {"type": "reasoning.delta", field: value}
    return {"choices": [{"delta": {field: value}}]}


APART = [("compat", "reasoning"), ("compat", "reasoning_content"), ("native", "content")]
APART_IDS = ["reasoning", "reasoning_content", "reasoning.delta"]


@pytest.mark.parametrize(("route", "field"), APART, ids=APART_IDS)
async def test_reasoning_sent_apart_has_the_reasoning_message(ask, route, field):
    text, sent = await ask(route, [_reasoning(route, field, "Some reasoning.")])

    assert sent == [{"type": "error", "message": ONLY_REASONING}]
    assert "Some reasoning" not in text


@pytest.mark.parametrize(("route", "field"), APART, ids=APART_IDS)
async def test_reasoning_sent_apart_before_an_answer_ends_with_done(ask, route, field):
    events = [_reasoning(route, field, "Some reasoning."), _delta(route, "Ada did.")]

    text, sent = await ask(route, events)

    assert [e["type"] for e in sent] == ["delta", "done"]
    assert sent[0]["text"] == "Ada did."
    assert "Some reasoning" not in text


@pytest.mark.parametrize("value", ["", None], ids=["empty", "null"])
@pytest.mark.parametrize(("route", "field"), APART, ids=APART_IDS)
async def test_an_empty_reasoning_field_is_not_reasoning(ask, route, field, value):
    _, sent = await ask(route, [_reasoning(route, field, value)])

    assert sent == [{"type": "error", "message": NO_TEXT}]


# ---------------------------------------------------------------------------
# The model key in the error words, however its characters are written
# ---------------------------------------------------------------------------


def _percent(text: str) -> str:
    return "".join(f"%{ord(char):02X}" for char in text)


def _numbered(text: str) -> str:
    return "".join(f"\\u{ord(char):04x}" for char in text)


SLASHED = "made-up/model+key"
WRITTEN = {
    "backslash before the slash": r"made-up\/model+key",
    "numbered, lower case": r"made-up\u002fmodel\u002bkey",
    "numbered, upper case": r"made-up\u002Fmodel\u002Bkey",
    "percent, upper case": "made-up%2Fmodel%2Bkey",
    "percent, lower case": "made-up%2fmodel%2bkey",
    "partly": "made-up%2Fmodel+key",
    "mixed": r"made\u002Dup\/model%2Bk%65y",
    "all percent": _percent(SLASHED),
    "all numbered": _numbered(SLASHED),
}


@pytest.mark.parametrize("written", WRITTEN.values(), ids=WRITTEN.keys())
@pytest.mark.parametrize("route", ROUTES)
async def test_a_rewritten_key_is_replaced_too(ask, route, written):
    words = f"Bearer {written} was sent"

    text, sent = await ask(route, _error(route, {"message": words}), llm_api_key=SLASHED)

    assert sent[0]["message"] == "The model reported an error: Bearer *** was sent"
    assert "model+" not in text
    assert "made" not in text


@pytest.mark.parametrize(
    "words",
    ["made-up/...+key", r"made-up\/model", "made-up%2", "up%2Fmodel%2Bkey"],
    ids=["shortened in the middle", "end missing", "cut inside a form", "start missing"],
)
@pytest.mark.parametrize("route", ROUTES)
async def test_a_shortened_key_stays_as_it_is(ask, route, words):
    _, sent = await ask(route, _error(route, {"message": words}), llm_api_key=SLASHED)

    assert sent[0]["message"] == f"The model reported an error: {words}"


QUOTED = 'made-up"model\\key'


@pytest.mark.parametrize(
    "written",
    [
        QUOTED,
        r"made-up\"model\\key",
        r"made-up\u0022model\u005Ckey",
        "made-up%22model%5ckey",
        'made-up\\"model\\key',
    ],
    ids=["as it is", "as JSON", "numbered", "percent", "partly"],
)
@pytest.mark.parametrize("route", ROUTES)
async def test_a_key_with_a_quote_and_a_backslash(ask, route, written):
    words = f"got {written}."

    _, sent = await ask(route, _error(route, {"message": words}), llm_api_key=QUOTED)

    assert sent[0]["message"] == "The model reported an error: got ***."


@pytest.mark.parametrize(
    ("key", "words"),
    [
        (SLASHED, SLASHED + SLASHED),
        (SLASHED, SLASHED + _percent(SLASHED) + _numbered(SLASHED)),
        ("made-made", "made-made-made"),
        ("made%41up", "made%41up"),
        ("made%up", "made%25up"),
    ],
    ids=["adjacent", "adjacent, rewritten", "overlapping", "percent in the key", "percent twice"],
)
@pytest.mark.parametrize("route", ROUTES)
async def test_keys_next_to_each_other_are_one_stretch(ask, route, key, words):
    _, sent = await ask(route, _error(route, {"message": f"<{words}>"}), llm_api_key=key)

    assert sent[0]["message"] == "The model reported an error: <***>"


@pytest.mark.parametrize(
    "written",
    [SLASHED, _percent(SLASHED), _numbered(SLASHED)],
    ids=["plain", "percent", "numbered"],
)
@pytest.mark.parametrize("route", ROUTES)
async def test_a_key_across_the_read_limit_is_found_whole(ask, route, written):
    """Copies of the key fill what is read, and the last one ends past it."""
    words = written * (4_000 // len(written) + 1)
    assert 4_000 % len(written) != 0

    _, sent = await ask(route, _error(route, {"message": words}), llm_api_key=SLASHED)

    assert sent[0]["message"] == "The model reported an error: ***"


@pytest.mark.parametrize("route", ROUTES)
async def test_an_error_given_as_plain_text_has_the_key_replaced(ask, route):
    words = r"Bearer made-up\/model+key refused"

    _, sent = await ask(route, _error(route, words), llm_api_key=SLASHED)

    assert sent[0]["message"] == "The model reported an error: Bearer *** refused"


# ---------------------------------------------------------------------------
# Native pieces that are not text
# ---------------------------------------------------------------------------

NOT_TEXT = [5, 1.5, True, {"text": "x"}, ["x"]]
NOT_TEXT_IDS = ["integer", "number", "boolean", "object", "list"]
CARRIERS = [("message.delta", "content"), ("message.delta", "delta"), ("message", "content")]


@pytest.mark.parametrize("value", NOT_TEXT, ids=NOT_TEXT_IDS)
@pytest.mark.parametrize(("kind", "field"), CARRIERS)
async def test_a_native_piece_that_is_not_text_is_skipped(ask, kind, field, value):
    events = [
        _delta("native", "Ada "),
        {"type": kind, field: value},
        _delta("native", "did."),
    ]

    _, sent = await ask("native", events)

    assert sent[:-1] == [{"type": "delta", "text": "Ada "}, {"type": "delta", "text": "did."}]
    assert sent[-1]["type"] == "done"


@pytest.mark.parametrize("value", NOT_TEXT, ids=NOT_TEXT_IDS)
@pytest.mark.parametrize(("kind", "field"), CARRIERS)
async def test_native_pieces_that_are_not_text_are_no_answer(ask, kind, field, value):
    _, sent = await ask("native", [{"type": kind, field: value}])

    assert sent == [{"type": "error", "message": NO_TEXT}]

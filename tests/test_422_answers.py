"""
A 422 names the field and the reason, and never repeats a value that was sent.

The routes and their fields are read from the app's own schema, so a route added
later is covered as well.
"""

from __future__ import annotations

import json
from urllib.parse import quote

import pytest

# Every value sent holds this word, or is one of the numbers below, so an answer
# that repeats a value can be told by searching it.
MARK = "Zqvx"
BIG = 987654321987
SMALL = -987654321987
ZERO_ID = "00000000-0000-0000-0000-000000000000"
UNKNOWN = "not_a_field"


def _clean(r, sent: str) -> list[dict]:
    """The errors of a 422 that keeps what was sent to itself."""
    assert r.status_code == 422, (sent, r.status_code, r.text[:300])
    lowered = r.text.lower()
    for value in (MARK.lower(), str(BIG)):
        assert value not in lowered, (sent, r.text[:300])
    errors = r.json()["detail"]
    for error in errors:
        assert error["input"] is None, (sent, error)
        # The dashboard shows `msg`; `loc` and `type` are for other clients.
        assert error["msg"] and error["type"] and error["loc"], (sent, error)
    return errors


async def _send(client, headers, method, path, content: bytes | None):
    if content is not None:
        headers = {**headers, "Content-Type": "application/json"}
    return await client.request(method.upper(), path, content=content, headers=headers)


def _encoded(body: object) -> bytes:
    """With JSON escapes, so that half a character reaches the server."""
    return json.dumps(body).encode("ascii")


class _Schema:
    def __init__(self, app):
        self._document = app.openapi()

    def resolve(self, schema: dict) -> dict:
        if "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[1]
            return self.resolve(self._document["components"]["schemas"][name])
        if "anyOf" in schema:
            [chosen] = [s for s in schema["anyOf"] if s.get("type") != "null"]
            return self.resolve(chosen)
        return schema

    def operations(self):
        for path, methods in self._document["paths"].items():
            for method, operation in methods.items():
                yield method, path, operation

    def json_bodies(self):
        for method, path, operation in self.operations():
            content = operation.get("requestBody", {}).get("content", {})
            if "application/json" in content:
                url = path
                for name in [p["name"] for p in operation.get("parameters", [])]:
                    url = url.replace("{" + name + "}", ZERO_ID)
                yield method, url, self.resolve(content["application/json"]["schema"])

    def valid(self, schema: dict) -> object:
        """A value the field accepts, with the mark in it where it is free text."""
        schema = self.resolve(schema)
        kind = schema.get("type")
        if kind == "object":
            return {k: self.valid(v) for k, v in schema.get("properties", {}).items()}
        if kind == "array":
            return [self.valid(schema["items"])]
        if kind == "integer":
            return max(schema.get("minimum", 1), 1)
        if schema.get("format") == "uuid":
            return ZERO_ID
        if schema.get("pattern") == "^(user|assistant)$":
            return "user"
        return MARK.lower()

    def refused(self, schema: dict):
        """(what is wrong, value) for each way the schema says a field is refused."""
        schema = self.resolve(schema)
        kind = schema.get("type")
        if kind == "string":
            yield "wrong type", [MARK]
            if "maxLength" in schema:
                yield "too long", (MARK * (schema["maxLength"] // len(MARK) + 1))
            if "pattern" in schema:
                yield "pattern", f"{MARK} !"
            if schema.get("format") == "uuid":
                yield "not an id", f"{MARK}-{MARK}"
            return
        yield "wrong type", {MARK: MARK} if kind != "object" else MARK
        if kind == "integer":
            yield "too large", BIG
            yield "too small", SMALL
        if kind == "array":
            for what, value in self.refused(schema["items"]):
                yield f"item: {what}", [value]
        if kind == "object":
            for name, field in schema.get("properties", {}).items():
                for what, value in self.refused(field):
                    yield f"{name}: {what}", {**self.valid(schema), name: value}
            for name in schema.get("required", []):
                rest = self.valid(schema)
                del rest[name]
                yield f"{name}: missing", rest


@pytest.fixture
def schema(app):
    return _Schema(app)


class TestEveryJsonRoute:
    async def test_wrong_type_too_long_and_missing(self, schema, client, auth_headers):
        covered = set()
        for method, url, model in schema.json_bodies():
            covered.add(url)
            for what, body in schema.refused(model):
                # A number is in range for one of the two bounds only.
                if what.endswith("too small") and "minimum" not in json.dumps(model):
                    continue
                r = await _send(client, auth_headers, method, url, _encoded(body))

                _clean(r, f"{url} {what}")

        assert covered >= {
            "/api/search",
            "/api/chat",
            "/api/chat/stream",
            "/api/ingest/text",
            "/api/spaces",
            f"/api/chunks/{ZERO_ID}/move",
            "/api/graph/entities/merge",
        }

    async def test_an_unknown_field_is_named_without_its_value(self, schema, client, auth_headers):
        covered = set()
        for method, url, model in schema.json_bodies():
            if model.get("additionalProperties") is not False:
                continue
            covered.add(url)
            body = {**schema.valid(model), UNKNOWN: MARK}

            r = await _send(client, auth_headers, method, url, _encoded(body))

            errors = _clean(r, url)
            assert any(UNKNOWN in e["loc"] for e in errors), (url, errors)

        assert covered >= {"/api/search", "/api/chat", "/api/chat/stream", "/api/ingest/text"}

    @pytest.mark.parametrize(
        "content",
        [
            f'{{"a": "{MARK}'.encode(),
            f'{{"a": "{MARK}",}}'.encode(),
            f'{{"a": "{MARK}\\q"}}'.encode(),
            MARK.encode(),
            f'"{MARK}"'.encode(),
            f'["{MARK}"]'.encode(),
            str(BIG).encode(),
            None,
        ],
        ids=["cut-off", "comma", "escape", "not-json", "string", "list", "number", "no-body"],
    )
    async def test_wrong_json(self, schema, client, auth_headers, content):
        for method, url, _model in schema.json_bodies():
            r = await _send(client, auth_headers, method, url, content)

            _clean(r, url)


class TestQueryAndPathParameters:
    async def test_every_refused_value(self, schema, client, auth_headers):
        covered = set()
        for method, path, operation in schema.operations():
            for parameter in operation.get("parameters", []):
                name, where = parameter["name"], parameter["in"]
                if where not in ("path", "query"):
                    continue
                field = schema.resolve(parameter["schema"])
                kind = field.get("type")
                values = []
                if kind == "integer":
                    values = [MARK] + ([str(BIG)] if "maximum" in field else [str(SMALL)])
                elif kind == "boolean" or field.get("format") == "uuid":
                    values = [MARK]
                else:
                    if "pattern" in field:
                        values.append(f"{MARK} !")
                    if "maxLength" in field:
                        values.append(MARK * (field["maxLength"] // len(MARK) + 1))
                    if not values:
                        # Free text is refused for a NUL character only.
                        values = [f"{MARK}\x00"]
                for value in values:
                    url = path
                    if where == "path":
                        url = url.replace("{" + name + "}", quote(value, safe=""))
                    else:
                        url = f"{url}?{name}={quote(value, safe='')}"
                    for other in operation["parameters"]:
                        url = url.replace("{" + other["name"] + "}", ZERO_ID)
                    body = b"{}" if "requestBody" in operation else None

                    r = await _send(client, auth_headers, method, url, body)

                    errors = _clean(r, f"{method} {url}")
                    assert any(e["loc"] == [where, name] for e in errors), (url, errors)
                    covered.add((path, name))

        assert covered >= {
            ("/api/chunks", "space"),
            ("/api/chunks", "sort"),
            ("/api/chunks", "include_forgotten"),
            ("/api/chunks/{chunk_id}", "chunk_id"),
            ("/api/spaces/{name}", "name"),
            ("/api/graph/entities", "type"),
            ("/api/graph/relationships", "entity_id"),
            ("/api/graph/visualize", "max_nodes"),
        }


class TestOurOwnChecks:
    """The checks written here name the field in `msg`."""

    @pytest.mark.parametrize(
        ("path", "body", "field"),
        [
            ("/api/search", {"query": "Ada", "since": f"{MARK}\ud800"}, "since"),
            ("/api/search", {"query": "Ada", "spaces": [f"{MARK}\ud800"]}, "spaces"),
            ("/api/search", {"query": "Ada", "spaces": [f"{MARK}\x00"]}, "spaces"),
            ("/api/chat", {"question": "Ada", "spaces": [f"{MARK}\ud800"]}, "spaces"),
            ("/api/chat/stream", {"question": "Ada", "spaces": [f"{MARK}\ud800"]}, "spaces"),
            ("/api/chat", {"question": "Ada", "model": f"{MARK}\ud800"}, "model"),
            ("/api/chat/stream", {"question": "Ada", "model": f"{MARK}\ud800"}, "model"),
            ("/api/chat", {"question": "Ada", "llm_api_key": f"{MARK} x"}, "llm_api_key"),
            ("/api/ingest/text", {"text": f"{MARK}\x00"}, "text"),
            ("/api/spaces", {"name": "ada", "description": f"{MARK}\x00"}, "description"),
            (f"/api/chunks/{ZERO_ID}/move", {"target_space": f"{MARK}\x00"}, "target_space"),
        ],
    )
    async def test_the_message_names_the_field(self, client, auth_headers, path, body, field):
        r = await _send(client, auth_headers, "post", path, _encoded(body))

        [error] = _clean(r, path)
        assert error["msg"].startswith(f"{field} must "), error
        assert error["loc"] == ["body", field]

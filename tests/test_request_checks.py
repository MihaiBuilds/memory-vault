"""
Checks that run before a request body is read.

A request that needs a token is checked against the database first, and a
request without a valid one is refused before any of its body is taken off the
connection. Bodies have a size limit per route, counted as they arrive, so one
that carries no Content-Length is stopped too. With login off, a request must
come from a name the server answers to, and from a page it knows.

The body is a generator that counts the bytes pulled from it, so "was not read"
is measured, not assumed. The generator hands out 1 MiB pieces from one shared
buffer, which keeps a 100 MB body cheap to send.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from memory_vault.api.app import create_app
from memory_vault.api.deps import create_token, revoke_token
from memory_vault.models.db import execute_query, fetch_one

MIB = 1024 * 1024
_PIECE = b"x" * MIB
RELAY = ("198.51.100.7", 4711)
UNKNOWN_TOKEN = "mv_" + "A" * 43


class Body:
    """A request body that counts how much of it was pulled."""

    def __init__(self, size: int, prefix: bytes = b"", suffix: bytes = b"") -> None:
        self.prefix = prefix
        self.suffix = suffix
        self.payload = size
        self.consumed = 0

    @property
    def length(self) -> int:
        return len(self.prefix) + self.payload + len(self.suffix)

    async def __aiter__(self):
        if self.prefix:
            self.consumed += len(self.prefix)
            yield self.prefix
        left = self.payload
        while left > 0:
            piece = _PIECE[: min(left, MIB)]
            left -= len(piece)
            self.consumed += len(piece)
            yield piece
        if self.suffix:
            self.consumed += len(self.suffix)
            yield self.suffix


_BOUNDARY = "mvboundary"
_FILE_PREFIX = (
    f"--{_BOUNDARY}\r\n"
    'Content-Disposition: form-data; name="file"; filename="big.txt"\r\n'
    "Content-Type: text/plain\r\n\r\n"
).encode()
_FILE_SUFFIX = f"\r\n--{_BOUNDARY}--\r\n".encode()
_FILES_PREFIX = _FILE_PREFIX.replace(b'name="file"', b'name="files"')


def upload_body(size: int, many: bool = False) -> Body:
    return Body(size, _FILES_PREFIX if many else _FILE_PREFIX, _FILE_SUFFIX)


def json_body(size: int) -> Body:
    return Body(size, b'{"query": "', b'"}')


def _headers(body: Body, framing: str, content_type: str, token: str | None) -> dict[str, str]:
    headers = {"Content-Type": content_type}
    if framing == "length":
        headers["Content-Length"] = str(body.length)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return headers


UPLOAD_TYPE = f"multipart/form-data; boundary={_BOUNDARY}"
ROUTES = {
    "file": ("/api/ingest/file", UPLOAD_TYPE, lambda n: upload_body(n)),
    "search": ("/api/search", "application/json", json_body),
}


def make_client(app, base_url: str = "http://test", peer=("127.0.0.1", 5000)) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, client=peer), base_url=base_url)


async def _expired_token() -> str:
    token = await create_token("expired-one")
    await execute_query(
        "UPDATE api_tokens SET expires_at = now() - interval '1 hour' WHERE token_prefix = %s",
        (token[:11],),
    )
    return token


async def _revoked_token() -> str:
    token = await create_token("revoked-one")
    assert await revoke_token(token[:11])
    return token


async def _token_for(case: str) -> str | None:
    return {
        "no_header": None,
        "unknown_token": UNKNOWN_TOKEN,
        "revoked": await _revoked_token() if case == "revoked" else None,
        "expired": await _expired_token() if case == "expired" else None,
    }[case]


class TestARequestWithoutAValidTokenIsRefusedBeforeItsBodyIsRead:
    @pytest.mark.parametrize("framing", ["length", "chunked"])
    @pytest.mark.parametrize("case", ["no_header", "unknown_token", "revoked", "expired"])
    @pytest.mark.parametrize("route", ["file", "search"])
    async def test_refused_without_reading(self, app, route, case, framing):
        path, content_type, build = ROUTES[route]
        token = await _token_for(case)
        body = build(40 * MIB)

        async with make_client(app) as client:
            r = await client.post(
                path, content=body, headers=_headers(body, framing, content_type, token)
            )

        assert r.status_code == 401, r.text
        assert body.consumed == 0, f"{body.consumed} bytes of the body were read before the 401"

    async def test_the_batch_route_is_checked_first_too(self, app):
        body = upload_body(120 * MIB, many=True)

        async with make_client(app) as client:
            r = await client.post(
                "/api/ingest/files",
                content=body,
                headers=_headers(body, "chunked", UPLOAD_TYPE, UNKNOWN_TOKEN),
            )

        assert r.status_code == 401
        assert body.consumed == 0

    async def test_a_token_in_a_scheme_that_is_not_bearer_is_refused_unread(self, app):
        body = json_body(40 * MIB)

        async with make_client(app) as client:
            r = await client.post(
                "/api/search",
                content=body,
                headers={
                    "Authorization": f"Basic {UNKNOWN_TOKEN}",
                    "Content-Type": "application/json",
                },
            )

        assert r.status_code == 401
        assert body.consumed == 0

    async def test_the_refusal_names_the_same_reasons_as_before(self, app):
        expired = await _expired_token()

        async with make_client(app) as client:
            missing = await client.get("/api/spaces")
            unknown = await client.get(
                "/api/spaces", headers={"Authorization": f"Bearer {UNKNOWN_TOKEN}"}
            )
            late = await client.get("/api/spaces", headers={"Authorization": f"Bearer {expired}"})

        assert missing.json()["detail"] == "Missing or invalid Authorization header"
        assert unknown.json()["detail"] == "Invalid or revoked token"
        assert late.json()["detail"] == "Token expired"
        assert missing.headers["www-authenticate"] == "Bearer"

    async def test_login_off_does_not_open_the_transport_for_bodies(self, monkeypatch):
        monkeypatch.setenv("MCP_HTTP_ENABLED", "true")
        monkeypatch.setenv("API_AUTH_ENABLED", "false")
        app = create_app()
        body = json_body(40 * MIB)

        async with make_client(app, "http://localhost:8000") as client:
            r = await client.post(
                "/api/mcp/http",
                content=body,
                headers={"Content-Type": "application/json", "Content-Length": str(body.length)},
            )

        assert r.status_code == 401
        assert body.consumed == 0

    async def test_a_revoked_token_stops_working_on_the_next_request(self, app):
        token = await create_token("soon-revoked")
        headers = {"Authorization": f"Bearer {token}"}

        async with make_client(app) as client:
            before = await client.get("/api/spaces", headers=headers)
            assert await revoke_token(token[:11])
            after = await client.get("/api/spaces", headers=headers)

        assert before.status_code == 200
        assert after.status_code == 401


class TestBodySizeLimits:
    async def test_a_json_body_over_its_limit_is_refused_by_its_length_unread(
        self, app, auth_token
    ):
        body = json_body(17 * MIB)

        async with make_client(app) as client:
            r = await client.post(
                "/api/search",
                content=body,
                headers=_headers(body, "length", "application/json", auth_token),
            )

        assert r.status_code == 413, r.text
        assert body.consumed == 0

    async def test_a_json_body_without_a_length_is_stopped_once_it_passes_the_limit(
        self, app, auth_token
    ):
        body = json_body(60 * MIB)

        async with make_client(app) as client:
            r = await client.post(
                "/api/search",
                content=body,
                headers=_headers(body, "chunked", "application/json", auth_token),
            )

        assert r.status_code == 413, r.text
        assert body.consumed <= 16 * MIB + 2 * MIB, f"read {body.consumed} bytes"

    async def test_a_single_file_over_its_limit_is_refused_unread(self, app, auth_token):
        body = upload_body(27 * MIB)

        async with make_client(app) as client:
            r = await client.post(
                "/api/ingest/file",
                content=body,
                headers=_headers(body, "length", UPLOAD_TYPE, auth_token),
            )

        assert r.status_code == 413, r.text
        assert body.consumed == 0

    async def test_a_single_file_without_a_length_is_stopped_once_it_passes_the_limit(
        self, app, auth_token
    ):
        body = upload_body(80 * MIB)

        async with make_client(app) as client:
            r = await client.post(
                "/api/ingest/file",
                content=body,
                headers=_headers(body, "chunked", UPLOAD_TYPE, auth_token),
            )

        assert r.status_code == 413, r.text
        assert body.consumed <= 26 * MIB + 2 * MIB, f"read {body.consumed} bytes"

    async def test_a_batch_over_its_limit_is_refused_as_a_whole_unread(self, app, auth_token):
        body = upload_body(102 * MIB, many=True)

        async with make_client(app) as client:
            r = await client.post(
                "/api/ingest/files",
                content=body,
                headers=_headers(body, "length", UPLOAD_TYPE, auth_token),
            )

        assert r.status_code == 413, r.text
        assert body.consumed == 0

    async def test_a_batch_without_a_length_is_stopped_once_it_passes_the_limit(
        self, app, auth_token
    ):
        body = upload_body(130 * MIB, many=True)

        async with make_client(app) as client:
            r = await client.post(
                "/api/ingest/files",
                content=body,
                headers=_headers(body, "chunked", UPLOAD_TYPE, auth_token),
            )

        assert r.status_code == 413, r.text
        assert body.consumed <= 101 * MIB + 2 * MIB, f"read {body.consumed} bytes"

    async def test_a_length_that_is_not_a_number_is_a_bad_request(self, app, auth_token):
        async with make_client(app) as client:
            r = await client.post(
                "/api/search",
                content=b"{}",
                headers={
                    "Authorization": f"Bearer {auth_token}",
                    "Content-Type": "application/json",
                    "Content-Length": "12abc",
                },
            )

        assert r.status_code == 400, r.text

    async def test_an_text_at_the_documented_limit_is_still_stored(self, app, auth_token):
        text = "word " * 199_999 + "end"
        assert len(text) <= 1_000_000

        async with make_client(app) as client:
            r = await client.post(
                "/api/ingest/text",
                json={"text": text, "space": "limits-text"},
                headers={"Authorization": f"Bearer {auth_token}"},
            )

        assert r.status_code == 200, r.text[:300]

    async def test_a_search_at_the_documented_limit_is_answered(self, app, auth_token):
        async with make_client(app) as client:
            r = await client.post(
                "/api/search",
                json={"query": "a" * 8000},
                headers={"Authorization": f"Bearer {auth_token}"},
            )

        assert r.status_code == 200, r.text[:300]


class TestLoginOffOnlyAnswersToItsOwnPages:
    """With login off, the server answers to its own names and its own pages."""

    @pytest.fixture
    def off(self, monkeypatch):
        monkeypatch.setenv("API_AUTH_ENABLED", "false")
        monkeypatch.setenv("API_CORS_ORIGINS", "*")
        return create_app()

    async def test_another_origin_is_refused_on_get(self, off):
        async with make_client(off, "http://localhost:8000") as client:
            r = await client.get("/api/spaces", headers={"Origin": "http://localhost:3000"})

        assert r.status_code == 403
        assert "access-control-allow-origin" not in r.headers

    async def test_another_origin_is_refused_on_post(self, off):
        before = await fetch_one("SELECT COUNT(*) AS n FROM chunks")

        async with make_client(off, "http://localhost:8000") as client:
            r = await client.post(
                "/api/ingest/text",
                json={"text": "written from another page", "space": "off-1"},
                headers={"Origin": "http://localhost:3000"},
            )

        after = await fetch_one("SELECT COUNT(*) AS n FROM chunks")
        assert r.status_code == 403
        assert after["n"] == before["n"]

    async def test_another_origin_is_refused_on_delete(self, off):
        chunk = await fetch_one(
            "INSERT INTO chunks (space_id, content, chunk_index) "
            "VALUES ((SELECT id FROM memory_spaces WHERE name = 'default'), 'keep me', 0) "
            "RETURNING id"
        )

        async with make_client(off, "http://localhost:8000") as client:
            r = await client.delete(
                f"/api/chunks/{chunk['id']}", headers={"Origin": "http://localhost:3000"}
            )

        row = await fetch_one(
            "SELECT (metadata->>'forgotten') AS gone FROM chunks WHERE id = %s", (chunk["id"],)
        )
        assert r.status_code == 403
        assert row is not None and row["gone"] is None

    @pytest.mark.parametrize(
        "host",
        [
            "other.example",
            "other.example:8000",
            "localhost.other.example",
            "127.0.0.1.other.example",
            "localhost:80x",
            "localhost:",
            "user@localhost",
            "localhost:8000, other.example",
            "",
        ],
    )
    async def test_a_name_that_is_not_loopback_or_listed_is_a_bad_request(self, off, host):
        async with make_client(off, "http://localhost:8000") as client:
            r = await client.get("/api/spaces", headers={"Host": host})

        assert r.status_code == 400, f"{host!r} answered {r.status_code}"

    @pytest.mark.parametrize(
        "host", ["localhost", "localhost:8000", "127.0.0.1:8000", "[::1]:8000", "LOCALHOST:9000"]
    )
    async def test_loopback_names_on_any_port_are_answered(self, off, host):
        async with make_client(off, "http://localhost:8000") as client:
            r = await client.get("/api/spaces", headers={"Host": host})

        assert r.status_code == 200, f"{host!r} answered {r.status_code}"

    async def test_a_request_without_an_origin_header_is_answered(self, off):
        async with make_client(off, "http://localhost:8000") as client:
            r = await client.get("/api/spaces")

        assert r.status_code == 200

    async def test_the_servers_own_page_is_answered(self, off):
        async with make_client(off, "http://localhost:8000") as client:
            r = await client.post(
                "/api/ingest/text",
                json={"text": "written from the dashboard", "space": "off-own"},
                headers={"Origin": "http://localhost:8000"},
            )

        assert r.status_code == 200, r.text

    @pytest.mark.parametrize(
        "origin",
        [
            "null",
            "",
            "https://localhost:8000",
            "http://localhost",
            "http://127.0.0.1:8000",
            "http://localhost:8000.other.example",
            "http://localhost:8000/path",
            "http://user@localhost:8000",
            "file://",
        ],
    )
    async def test_an_origin_that_is_not_the_servers_own_is_refused(self, off, origin):
        async with make_client(off, "http://localhost:8000") as client:
            r = await client.get("/api/spaces", headers={"Origin": origin})

        assert r.status_code == 403, f"{origin!r} answered {r.status_code}"

    async def test_a_preflight_from_another_page_is_not_approved(self, off):
        async with make_client(off, "http://localhost:8000") as client:
            r = await client.options(
                "/api/ingest/text",
                headers={
                    "Origin": "http://localhost:3000",
                    "Access-Control-Request-Method": "POST",
                },
            )

        assert r.headers.get("access-control-allow-origin") is None

    async def test_a_listed_origin_is_answered_and_readable_and_others_are_not(self, monkeypatch):
        monkeypatch.setenv("API_AUTH_ENABLED", "false")
        monkeypatch.setenv("API_CORS_ORIGINS", "http://localhost:3000,*")
        app = create_app()

        async with make_client(app, "http://localhost:8000") as client:
            listed = await client.get("/api/spaces", headers={"Origin": "http://localhost:3000"})
            other = await client.get("/api/spaces", headers={"Origin": "http://localhost:3001"})

        assert listed.status_code == 200
        assert listed.headers["access-control-allow-origin"] == "http://localhost:3000"
        assert other.status_code == 403
        assert other.headers.get("access-control-allow-origin") is None

    async def test_a_listed_name_is_answered_on_its_port_only(self, monkeypatch):
        monkeypatch.setenv("API_AUTH_ENABLED", "false")
        monkeypatch.setenv("API_CORS_ORIGINS", "http://mybox:8000")
        app = create_app()

        async with make_client(app, "http://mybox:8000") as client:
            listed = await client.get("/api/spaces")
            own_page = await client.get("/api/spaces", headers={"Origin": "http://mybox:8000"})
            other_port = await client.get("/api/spaces", headers={"Host": "mybox:9999"})

        assert listed.status_code == 200
        assert own_page.status_code == 200
        assert other_port.status_code == 400

    async def test_names_listed_for_mcp_do_not_open_the_rest_api(self, monkeypatch):
        monkeypatch.setenv("API_AUTH_ENABLED", "false")
        monkeypatch.setenv("MCP_HTTP_ALLOWED_HOSTS", "mybox,mybox:*")
        app = create_app()

        async with make_client(app, "http://mybox:8000") as client:
            r = await client.get("/api/spaces")

        assert r.status_code == 400

    async def test_the_container_health_check_still_works(self, off):
        async with make_client(off, "http://localhost:8000") as client:
            r = await client.get("/api/health")

        assert r.status_code == 200, r.text

    async def test_the_start_says_that_login_is_off(self, monkeypatch, caplog):
        monkeypatch.setenv("API_AUTH_ENABLED", "false")

        with caplog.at_level("WARNING"):
            create_app()

        assert any("login is off" in r.getMessage().lower() for r in caplog.records)


class TestLoginOnIsUnchanged:
    async def test_a_wildcard_origin_list_still_answers_with_a_wildcard(
        self, monkeypatch, auth_token
    ):
        monkeypatch.setenv("API_CORS_ORIGINS", "*")
        app = create_app()

        async with make_client(app) as client:
            r = await client.get(
                "/api/spaces",
                headers={
                    "Origin": "http://elsewhere.example",
                    "Authorization": f"Bearer {auth_token}",
                },
            )

        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == "*"

    async def test_any_host_name_is_answered(self, app, auth_token):
        async with make_client(app, "http://anything.example:1234") as client:
            r = await client.get("/api/spaces", headers={"Authorization": f"Bearer {auth_token}"})

        assert r.status_code == 200

    async def test_no_warning_is_logged_at_start(self, caplog):
        with caplog.at_level("WARNING"):
            create_app()

        assert not any("login is off" in r.getMessage().lower() for r in caplog.records)


class TestMcpRefusalsAreTheTransportsOwn:
    """A refused MCP request with a body is answered by the transport, with no body read."""

    PATHS = [("POST", "/api/mcp/http"), ("POST", "/api/mcp/messages/")]

    def _app(self, monkeypatch, public_url: str | None = "https://vault.example.test"):
        monkeypatch.setenv("MCP_HTTP_ENABLED", "true")
        if public_url is not None:
            monkeypatch.setenv("MCP_HTTP_PUBLIC_URL", public_url)
        return create_app()

    @pytest.mark.parametrize("presented", [None, UNKNOWN_TOKEN])
    @pytest.mark.parametrize(("method", "path"), PATHS)
    @pytest.mark.parametrize("framing", ["length", "chunked"])
    async def test_the_answer_is_the_transports_and_no_body_byte_is_read(
        self, monkeypatch, presented, method, path, framing
    ):
        app = self._app(monkeypatch)
        headers = {"Authorization": f"Bearer {presented}"} if presented else {}
        body = json_body(40 * MIB)

        async with make_client(app, "http://127.0.0.1:8000") as client:
            reference = await client.get("/api/mcp/sse", headers=headers)
            r = await client.request(
                method,
                path,
                content=body,
                headers={**headers, **_headers(body, framing, "application/json", None)},
            )

        assert reference.status_code == r.status_code == 401
        assert r.headers["www-authenticate"] == reference.headers["www-authenticate"]
        assert r.json() == reference.json()
        assert r.headers["connection"] == "close"
        assert body.consumed == 0

    async def test_a_public_address_that_is_not_a_url_does_not_turn_the_answer_into_a_500(
        self, monkeypatch
    ):
        app = self._app(monkeypatch, public_url="not a url")

        async with make_client(app, "http://127.0.0.1:8000") as client:
            r = await client.post("/api/mcp/http", content=b"{}")

        assert r.status_code < 500

    async def test_with_mcp_off_the_application_answers_for_itself(self, monkeypatch):
        monkeypatch.delenv("MCP_HTTP_ENABLED", raising=False)
        app = create_app()

        async with make_client(app, "http://127.0.0.1:8000") as client:
            reference = await client.get("/api/mcp/http")
            r = await client.post("/api/mcp/http", content=b"{}")

        assert r.status_code == reference.status_code
        assert r.status_code >= 400

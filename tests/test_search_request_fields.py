"""
`POST /api/search` refuses a field it does not know.

A search with `space` instead of `spaces` used to run against every space and
say nothing. An unknown field is now a 422 that names it, and the callers in
this repository send only fields the request model has.
"""

from __future__ import annotations

import re
from pathlib import Path

from memory_vault.api.schemas import SearchRequest

ROOT = Path(__file__).resolve().parent.parent
KNOWN = set(SearchRequest.model_fields)


class TestUnknownFields:
    async def test_space_instead_of_spaces_is_422_and_names_the_field(self, client, auth_headers):
        r = await client.post(
            "/api/search", json={"query": "Ada", "space": "nope"}, headers=auth_headers
        )

        assert r.status_code == 422
        errors = r.json()["detail"]
        assert any("space" in e["loc"] for e in errors), errors

    async def test_an_unknown_field_holding_a_lone_surrogate_is_still_a_422(
        self, client, auth_headers
    ):
        r = await client.post(
            "/api/search",
            content=b'{"query": "Ada", "space": "\\ud800"}',
            headers={**auth_headers, "Content-Type": "application/json"},
        )

        assert r.status_code == 422, r.text

    async def test_an_unknown_field_named_with_a_lone_surrogate_is_still_a_422(
        self, client, auth_headers
    ):
        r = await client.post(
            "/api/search",
            content=b'{"query": "Ada", "\\ud800": 1}',
            headers={**auth_headers, "Content-Type": "application/json"},
        )

        assert r.status_code == 422, r.text

    async def test_spaces_still_works(self, client, auth_headers):
        r = await client.post(
            "/api/search", json={"query": "Ada", "spaces": ["default"]}, headers=auth_headers
        )

        assert r.status_code == 200, r.text

    async def test_every_known_field_is_still_accepted(self, client, auth_headers):
        body = {
            "query": "Ada",
            "spaces": ["default"],
            "since": "2026-01-01",
            "limit": 5,
            "ef_search": 100,
        }
        assert set(body) == KNOWN

        r = await client.post("/api/search", json=body, headers=auth_headers)

        assert r.status_code == 200, r.text

    async def test_the_documented_schema_says_no_extra_fields(self, client):
        schema = (await client.get("/openapi.json")).json()["components"]["schemas"][
            "SearchRequest"
        ]

        assert schema.get("additionalProperties") is False


class TestCallersInThisRepository:
    def test_the_dashboard_request_type_has_only_known_fields(self):
        source = (ROOT / "web" / "src" / "api.ts").read_text()
        block = re.search(r"export interface SearchRequest \{(.*?)\n\}", source, re.S)
        assert block, "the dashboard's SearchRequest type was not found"
        fields = set(re.findall(r"^\s*(\w+)\??:", block.group(1), re.M))

        assert fields, "no fields read from the dashboard's type"
        assert fields <= KNOWN, fields - KNOWN

    def test_the_search_page_sends_only_known_fields(self):
        source = (ROOT / "web" / "src" / "pages" / "Search.tsx").read_text()
        call = re.search(r"api\.search\(\{(.*?)\}\)", source, re.S)
        assert call, "the search page's call was not found"
        fields = set(re.findall(r"^\s*(\w+)\s*[:,]", call.group(1), re.M))

        assert fields, "no fields read from the search page's call"
        assert fields <= KNOWN, fields - KNOWN

    def test_the_security_script_sends_only_known_fields(self):
        source = (ROOT / "scripts" / "security-pentest.sh").read_text()
        bodies = re.findall(r"""--data '(\{"query"[^']*\})'""", source)
        fields = set()
        for body in bodies:
            fields |= set(re.findall(r'"(\w+)"\s*:', body))

        assert fields, "no search bodies read from the script"
        assert fields <= KNOWN, fields - KNOWN

    def test_the_readme_example_sends_only_known_fields(self):
        source = (ROOT / "README.md").read_text()
        example = re.search(
            r"curl -X POST http://localhost:8000/api/search(.*?)\n```", source, re.S
        )
        assert example, "the README's search example was not found"
        fields = set(re.findall(r'"(\w+)"\s*:', example.group(1)))

        assert fields, "no fields read from the README example"
        assert fields <= KNOWN, fields - KNOWN

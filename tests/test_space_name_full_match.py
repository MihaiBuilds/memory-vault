"""
One check for a space name, the same over REST, MCP and the command line.

A name is accepted only when the whole text matches the pattern. A name that
ends in a line break used to pass the check in the service (`$` also matches
before a final line break), so the first write to it created a second space
that looked like the first and that the API could not delete. Spaces that were
created that way earlier stay readable and usable.
"""

from __future__ import annotations

import argparse

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from memory_vault import cli
from memory_vault.mcp import server as mcp
from memory_vault.models import db as db_mod
from memory_vault.models.db import execute_query, fetch_all
from memory_vault.services.spaces import InvalidSpaceName, ensure_space, validate_space_name

BROKEN = "work\n"


@pytest.fixture
def keep_pool_open(monkeypatch):
    """The commands close the pool in `finally`; the suite shares one session pool."""

    async def _noop():
        return None

    monkeypatch.setattr(db_mod, "close_pool", _noop)


@pytest.fixture(autouse=True)
async def _remove_the_spaces_this_file_makes():
    names = (BROKEN, "work", "notes")
    yield
    await execute_query(
        "DELETE FROM chunks WHERE space_id IN (SELECT id FROM memory_spaces WHERE name = ANY(%s))",
        (list(names),),
        commit=True,
    )
    await execute_query(
        "DELETE FROM memory_spaces WHERE name = ANY(%s)", (list(names),), commit=True
    )


async def _space_names() -> list[str]:
    return [r["name"] for r in await fetch_all("SELECT name FROM memory_spaces")]


class TestServiceCheck:
    @pytest.mark.parametrize("name", [BROKEN, "work\r\n", "work\n\n", "\nwork"])
    def test_a_line_break_anywhere_is_refused(self, name):
        with pytest.raises(InvalidSpaceName):
            validate_space_name(name)

    @pytest.mark.parametrize("name", ["work", "side-projects", "a1", "0-9"])
    def test_names_without_a_line_break_are_accepted(self, name):
        validate_space_name(name)


class TestRest:
    async def test_first_write_to_a_name_with_a_line_break_is_refused_and_creates_no_space(
        self, client, auth_headers
    ):
        before = await _space_names()

        r = await client.post(
            "/api/ingest/text",
            json={"text": "some note", "space": BROKEN},
            headers=auth_headers,
        )

        assert 400 <= r.status_code < 500, r.text
        assert await _space_names() == before

    async def test_the_explicit_create_and_delete_refuse_it_too(self, client, auth_headers):
        before = await _space_names()

        created = await client.post("/api/spaces", json={"name": BROKEN}, headers=auth_headers)
        deleted = await client.delete("/api/spaces/work%0A", headers=auth_headers)

        assert created.status_code == 422
        assert deleted.status_code == 422
        assert await _space_names() == before

    async def test_a_plain_name_is_still_created_on_first_write(self, client, auth_headers):
        r = await client.post(
            "/api/ingest/text",
            json={"text": "some note", "space": "work"},
            headers=auth_headers,
        )

        assert r.status_code == 200, r.text
        assert "work" in await _space_names()


class TestMcp:
    async def test_remember_into_a_name_with_a_line_break_creates_no_space(self):
        before = await _space_names()

        with pytest.raises(ToolError, match="Unknown space"):
            await mcp.remember(text="some note", space=BROKEN)

        assert await _space_names() == before


class TestCommandLine:
    async def test_create_refuses_a_name_with_a_line_break(self, keep_pool_open, capsys):
        before = await _space_names()

        with pytest.raises(SystemExit) as exit_info:
            await cli._cmd_space(
                argparse.Namespace(
                    command="space", space_cmd="create", name=BROKEN, description=None
                )
            )

        assert exit_info.value.code == 1
        assert "Invalid space name" in capsys.readouterr().out
        assert await _space_names() == before

    async def test_create_refuses_a_reserved_name_like_the_api_does(self, keep_pool_open, capsys):
        before = await _space_names()

        with pytest.raises(SystemExit) as exit_info:
            await cli._cmd_space(
                argparse.Namespace(
                    command="space", space_cmd="create", name="admin", description=None
                )
            )

        assert exit_info.value.code == 1
        assert "reserved" in capsys.readouterr().out
        assert await _space_names() == before

    async def test_create_prints_a_refused_name_as_visible_text(self, keep_pool_open, capsys):
        with pytest.raises(SystemExit):
            await cli._cmd_space(
                argparse.Namespace(
                    command="space", space_cmd="create", name="a\x1b[31mb", description=None
                )
            )

        assert "\x1b" not in capsys.readouterr().out

    async def test_create_accepts_a_plain_name(self, keep_pool_open, capsys):
        await cli._cmd_space(
            argparse.Namespace(command="space", space_cmd="create", name="notes", description="d")
        )

        assert "Space created: notes" in capsys.readouterr().out
        assert "notes" in await _space_names()


class TestSpacesThatAlreadyHaveABrokenName:
    @pytest.fixture
    async def ghost(self):
        await execute_query("INSERT INTO memory_spaces (name) VALUES (%s)", (BROKEN,))

    async def test_they_stay_listed_and_usable(self, ghost, client, auth_headers):
        listed = await client.get("/api/spaces", headers=auth_headers)
        assert BROKEN in [s["name"] for s in listed.json()["spaces"]]

        written = await client.post(
            "/api/ingest/text", json={"text": "kept note", "space": BROKEN}, headers=auth_headers
        )
        assert written.status_code == 200, written.text

        found = await client.post(
            "/api/search", json={"query": "kept note", "spaces": [BROKEN]}, headers=auth_headers
        )
        assert found.status_code == 200
        assert [h["content"] for h in found.json()["results"]] == ["kept note"]

    async def test_ensure_space_returns_the_existing_one(self, ghost):
        first = await ensure_space(BROKEN)
        assert first == await ensure_space(BROKEN)

    async def test_the_command_line_still_lists_them(self, ghost, keep_pool_open, capsys):
        await cli._cmd_space(argparse.Namespace(command="space", space_cmd="list"))

        assert "work?" in capsys.readouterr().out

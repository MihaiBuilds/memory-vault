"""
One rule for naming spaces when reading.

Left out (or null) means every space. An empty value is refused. An unknown name
is no error: the answer names it, and it never widens the search.
"""

from __future__ import annotations

import asyncio
import json
import logging

import psycopg
import pytest
import pytest_asyncio
from mcp.server.mcpserver.exceptions import ToolError

from memory_vault import cli
from memory_vault.api.routers import chat as chat_router
from memory_vault.mcp import server as mcp_server
from memory_vault.models import db as db_mod
from memory_vault.models.db import execute_query, fetch_all, fetch_one
from memory_vault.services import search as search_mod
from memory_vault.services import spaces as spaces_mod
from memory_vault.services.ingestion import ingest_text
from tests.test_mcp_recall_arguments import _call, _call_over_http, _text

_NAMES = ("rule-a", "rule-b", "rule-new", "old\n")
DEAD_LLM = "http://127.0.0.1:1"
EMPTY_VALUES = ["", "   ", "\t"]
UNSTORABLE = ["a\x00b", "a\ud800b"]
SINGLE_SPACE_LISTS = ["/api/chunks", "/api/graph/entities", "/api/graph/relationships"]
GET_ROUTES = [*SINGLE_SPACE_LISTS, "/api/graph/visualize"]


async def _remove() -> None:
    for table in ("chunks", "entities"):
        await execute_query(
            f"DELETE FROM {table} WHERE space_id IN "
            "(SELECT id FROM memory_spaces WHERE name = ANY(%s))",
            (list(_NAMES),),
            commit=True,
        )
    await execute_query(
        "DELETE FROM memory_spaces WHERE name = ANY(%s)", (list(_NAMES),), commit=True
    )


@pytest_asyncio.fixture(autouse=True)
async def _two_spaces():
    await _remove()
    await spaces_mod.ensure_space("rule-a")
    await spaces_mod.ensure_space("rule-b")
    await ingest_text("Ada Lovelace wrote the first program in London.", space="rule-a")
    await ingest_text("Ada Lovelace kept a notebook about engines in Paris.", space="rule-b")
    yield
    await _remove()


async def _post_json(client, path: str, body, headers):
    """Post `body` as JSON escapes, so half a character reaches the server."""
    return await client.post(
        path,
        content=json.dumps(body).encode("ascii"),
        headers={**headers, "Content-Type": "application/json"},
    )


def _spaces_of(answer: dict, key: str = "results") -> set[str]:
    return {row["space"] for row in answer[key]}


# ---------------------------------------------------------------------------
# REST search
# ---------------------------------------------------------------------------


class TestRestSearch:
    @pytest.mark.parametrize("extra", [{}, {"spaces": None}])
    async def test_left_out_or_null_is_every_space(self, client, auth_headers, extra):
        r = await client.post("/api/search", json={"query": "Ada", **extra}, headers=auth_headers)

        assert r.status_code == 200, r.text
        assert _spaces_of(r.json()) == {"rule-a", "rule-b"}
        assert r.json()["unknown_spaces"] == []

    @pytest.mark.parametrize("value", [[], *[[v] for v in EMPTY_VALUES], ["rule-a", ""]])
    async def test_an_empty_value_is_refused(self, client, auth_headers, value):
        r = await _post_json(client, "/api/search", {"query": "Ada", "spaces": value}, auth_headers)

        assert r.status_code == 422, r.text
        assert "spaces must not be empty. Leave it out to use every space." in r.text

    @pytest.mark.parametrize("name", UNSTORABLE)
    async def test_nul_or_half_a_character_is_refused(self, client, auth_headers, name):
        body = {"query": "Ada", "spaces": ["rule-a", name]}
        r = await _post_json(client, "/api/search", body, auth_headers)

        assert r.status_code == 422, r.text
        assert "spaces must not contain a NUL character or half a character." in r.text

    async def test_an_unknown_name_is_named_once_and_never_widens(self, client, auth_headers):
        body = {"query": "Ada", "spaces": ["rule-a", "nope", "nope"]}
        r = await client.post("/api/search", json=body, headers=auth_headers)

        assert r.status_code == 200, r.text
        assert _spaces_of(r.json()) == {"rule-a"}
        assert r.json()["unknown_spaces"] == ["nope"]

    async def test_only_unknown_names_give_no_results(self, client, auth_headers):
        body = {"query": "Ada", "spaces": ["nope"]}
        r = await client.post("/api/search", json=body, headers=auth_headers)

        assert r.status_code == 200, r.text
        assert r.json()["results"] == []
        assert r.json()["unknown_spaces"] == ["nope"]

    @pytest.mark.parametrize("name", ["Rule-a", "all", "rule-ä", " rule-a", "rule-a "])
    async def test_names_are_compared_as_they_are(self, client, auth_headers, name):
        body = {"query": "Ada", "spaces": [name]}
        r = await client.post("/api/search", json=body, headers=auth_headers)

        assert r.json()["results"] == []
        assert r.json()["unknown_spaces"] == [name]

    async def test_a_space_with_an_old_broken_name_is_still_found(self, client, auth_headers):
        await execute_query("INSERT INTO memory_spaces (name) VALUES (%s)", ("old\n",), commit=True)
        await ingest_text("Ada Lovelace in the old space.", space="old\n")

        r = await client.post(
            "/api/search", json={"query": "Ada", "spaces": ["old\n"]}, headers=auth_headers
        )

        assert _spaces_of(r.json()) == {"old\n"}
        assert r.json()["unknown_spaces"] == []

    async def test_fifty_unknown_names_cost_one_query_and_are_cut(
        self, client, auth_headers, monkeypatch
    ):
        names = [f"nope-{i}" for i in range(49)] + ["x" * 100]
        calls = []

        for function in ("fetch_one", "fetch_all"):
            real = getattr(search_mod, function)

            async def _spy(sql, *a, _real=real, **kw):
                if "memory_spaces WHERE" in sql:
                    calls.append(sql)
                return await _real(sql, *a, **kw)

            monkeypatch.setattr(search_mod, function, _spy)

        r = await client.post(
            "/api/search", json={"query": "Ada", "spaces": names}, headers=auth_headers
        )

        assert r.json()["unknown_spaces"] == [*names[:49], "x" * 64]
        assert len(calls) == 1


class TestBelowTheEntryCheck:
    @pytest.mark.parametrize("names", [[], [""]])
    async def test_an_empty_list_or_an_empty_name_gives_no_results(self, names):
        ids, unknown = await search_mod.resolve_space_names(names)

        results, _variations, _ms = await search_mod.hybrid_search("Ada", space_ids=ids)

        assert ids == []
        assert unknown == names
        assert results == []

    async def test_an_empty_name_is_not_every_space_in_the_chunk_list(self):
        from memory_vault.services.chunks import list_chunk_rows

        rows, total = await list_chunk_rows(space="")

        assert (rows, total) == ([], 0)


# ---------------------------------------------------------------------------
# REST lists and graph
# ---------------------------------------------------------------------------


class TestRestLists:
    @pytest.mark.parametrize("path", GET_ROUTES)
    @pytest.mark.parametrize("value", EMPTY_VALUES)
    async def test_an_empty_space_is_refused(self, client, auth_headers, path, value):
        r = await client.get(path, params={"space": value}, headers=auth_headers)

        assert r.status_code == 422, r.text
        assert "space must not be empty. Leave it out to use every space." in r.text

    @pytest.mark.parametrize("path", GET_ROUTES)
    @pytest.mark.parametrize("field", ["space", "type"])
    async def test_nul_is_refused(self, client, auth_headers, path, field):
        if path == "/api/chunks" and field == "type":
            pytest.skip("the chunk list has no type")

        r = await client.get(f"{path}?{field}=a%00b", headers=auth_headers)

        assert r.status_code == 422, r.text
        assert f"{field} must not contain a NUL character or half a character." in r.text

    @pytest.mark.parametrize("path", GET_ROUTES)
    async def test_an_unknown_space_is_named_and_gives_nothing(self, client, auth_headers, path):
        r = await client.get(path, params={"space": "n" * 70}, headers=auth_headers)

        assert r.status_code == 200, r.text
        answer = r.json()
        assert answer["unknown_spaces"] == ["n" * 64]
        rows = [answer.get(k) for k in ("chunks", "entities", "relationships", "nodes", "edges")]
        assert not any(rows)
        assert not answer.get("total") and not answer.get("truncated")

    @pytest.mark.parametrize("path", GET_ROUTES)
    @pytest.mark.parametrize("params", [{}, {"space": "rule-a"}])
    async def test_a_known_or_no_space_names_nothing(self, client, auth_headers, path, params):
        r = await client.get(path, params=params, headers=auth_headers)

        assert r.status_code == 200, r.text
        assert r.json()["unknown_spaces"] == []

    async def test_the_chunk_list_keeps_to_the_space_asked_for(self, client, auth_headers):
        r = await client.get("/api/chunks?space=rule-b", headers=auth_headers)

        assert _spaces_of(r.json(), "chunks") == {"rule-b"}


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------


def _events(response) -> list[dict]:
    return [json.loads(x[6:]) for x in response.text.splitlines() if x.startswith("data: ")]


class TestChat:
    @pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
    @pytest.mark.parametrize("value", [[], [""], ["  "], ["a\x00"], ["\ud800"]])
    async def test_it_refuses_before_it_searches(
        self, client, auth_headers, monkeypatch, path, value
    ):
        async def _must_not_search(*a, **kw):
            raise AssertionError("searched")

        monkeypatch.setattr(chat_router, "hybrid_search", _must_not_search)

        body = {"question": "Ada", "spaces": value, "llm_url": DEAD_LLM}
        r = await _post_json(client, path, body, auth_headers)

        assert r.status_code == 422, r.text

    async def test_known_and_unknown(self, client, auth_headers):
        body = {"question": "Ada", "spaces": ["rule-a", "nope"], "llm_url": DEAD_LLM}

        r = await client.post("/api/chat", json=body, headers=auth_headers)

        assert r.status_code == 200, r.text
        assert _spaces_of(r.json(), "sources") == {"rule-a"}
        assert r.json()["unknown_spaces"] == ["nope"]

    async def test_stream_names_it_in_the_sources_event(self, client, auth_headers):
        body = {"question": "Ada", "spaces": ["rule-a", "nope"], "llm_url": DEAD_LLM}

        r = await client.post("/api/chat/stream", json=body, headers=auth_headers)

        sources = next(e for e in _events(r) if e["type"] == "sources")
        assert sources["unknown_spaces"] == ["nope"]
        assert {s["space"] for s in sources["sources"]} == {"rule-a"}

    async def test_only_unknown_never_calls_the_model(self, client, auth_headers, monkeypatch):
        async def _must_not_call(*a, **kw):
            raise AssertionError("model asked")

        monkeypatch.setattr(chat_router, "_detect_model", _must_not_call)

        r = await client.post(
            "/api/chat", json={"question": "Ada", "spaces": ["nope"]}, headers=auth_headers
        )

        assert r.json()["model"] == "none"
        assert r.json()["sources"] == []
        assert r.json()["unknown_spaces"] == ["nope"]


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


async def _recall(**kw) -> dict:
    return json.loads(await mcp_server.recall(query="Ada", **kw))


async def _list(**kw) -> dict:
    return json.loads(await mcp_server.list_memories(**kw))


async def _first_names() -> list[str]:
    """The space names an answer lists: other tests leave spaces behind."""
    rows = await fetch_all("SELECT name FROM memory_spaces ORDER BY name")
    return [r["name"] for r in rows][:20]


class TestMcp:
    @pytest.mark.parametrize("value", [[], [""], ["  "], ["rule-a", ""]])
    async def test_recall_refuses_an_empty_value(self, value):
        with pytest.raises(ToolError) as caught:
            await _recall(spaces=value)

        assert str(caught.value) == "spaces must not be empty. Leave it out to use every space."

    @pytest.mark.parametrize("name", UNSTORABLE)
    async def test_recall_refuses_nul_and_half_a_character(self, name):
        with pytest.raises(ToolError, match="spaces must not contain"):
            await _recall(spaces=[name])

    @pytest.mark.parametrize("value", EMPTY_VALUES)
    async def test_list_memories_refuses_an_empty_value(self, value):
        with pytest.raises(ToolError) as caught:
            await _list(space=value)

        assert str(caught.value) == "space must not be empty. Leave it out to use every space."

    @pytest.mark.parametrize("name", UNSTORABLE)
    async def test_list_memories_refuses_nul_and_half_a_character(self, name):
        with pytest.raises(ToolError, match="space must not contain"):
            await _list(space=name)

    async def test_recall_known_and_unknown(self):
        answer = await _recall(spaces=["rule-a", "nope"])

        assert _spaces_of(answer) == {"rule-a"}
        assert answer["unknown_spaces"] == ["nope"]
        assert answer["available_spaces"] == (await _first_names())
        assert answer["unknown_spaces_more"] == 0

    async def test_recall_only_unknown(self):
        answer = await _recall(spaces=["nope"])

        assert answer["results"] == []
        assert answer["unknown_spaces"] == ["nope"]

    async def test_nothing_is_added_when_all_are_known(self):
        for answer in (await _recall(spaces=["rule-a"]), await _recall(), await _list()):
            assert not [k for k in answer if "spaces" in k], answer.keys()

    async def test_list_memories_unknown(self):
        answer = await _list(space="nope")

        assert answer["memories"] == []
        assert answer["total"] == 0
        assert answer["next_offset"] is None
        assert answer["unknown_spaces"] == ["nope"]
        assert answer["available_spaces"] == (await _first_names())

    async def test_at_most_twenty_names_in_each_field(self):
        extra = [f"many-{i:02d}" for i in range(25)]
        for name in extra:
            await spaces_mod.ensure_space(name)
        total = (await fetch_one("SELECT count(*) AS n FROM memory_spaces"))["n"]
        try:
            answer = await _recall(spaces=["x" * 100, *[f"nope-{i}" for i in range(49)]])
        finally:
            await execute_query(
                "DELETE FROM memory_spaces WHERE name = ANY(%s)", (extra,), commit=True
            )

        assert len(answer["unknown_spaces"]) == 20
        assert answer["unknown_spaces"][0] == "x" * 64
        assert answer["unknown_spaces_more"] == 30
        assert len(answer["available_spaces"]) == 20
        assert answer["available_spaces_more"] == total - 20

    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [("recall", {"query": "Ada", "spaces": []}), ("list_memories", {"space": ""})],
    )
    async def test_over_http(self, monkeypatch, auth_headers, tool, arguments):
        result = await _call_over_http(monkeypatch, auth_headers, tool, arguments)

        assert "Leave it out to use every space." in result["content"][0]["text"]


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


@pytest.fixture
def keep_pool(monkeypatch):
    async def _noop():
        return None

    monkeypatch.setattr(db_mod, "close_pool", _noop)


class TestCli:
    @pytest.mark.parametrize("value", ["", "  "])
    async def test_an_empty_space_is_one_line_and_exit_1(self, keep_pool, capsys, value):
        with pytest.raises(SystemExit) as stop:
            await cli._cmd_search("Ada", value, 5)

        assert stop.value.code == 1
        out = capsys.readouterr()
        assert (out.out + out.err) == (
            "--space must not be empty. Leave it out to use every space.\n"
        )

    async def test_an_invalid_byte_is_one_line_and_exit_1(self, keep_pool, capsys):
        with pytest.raises(SystemExit) as stop:
            await cli._cmd_search("Ada", "a\udcff", 5)

        assert stop.value.code == 1
        out = capsys.readouterr()
        assert len((out.out + out.err).splitlines()) == 1
        assert "--space must not contain" in out.out

    async def test_an_unknown_space_is_named_on_stderr_and_exit_0(self, keep_pool, capsys):
        await cli._cmd_search("Ada", "nope", 5)

        out = capsys.readouterr()
        assert out.err == "Unknown space: nope\n"
        assert "Results: 0" in out.out
        assert "Lovelace" not in out.out

    async def test_a_terminal_escape_is_not_printed_raw(self, keep_pool, capsys):
        await cli._cmd_search("Ada", "a\x1b[31mb\n", 5)

        err = capsys.readouterr().err
        assert "\x1b" not in err
        assert len(err.splitlines()) == 1

    async def test_a_known_space(self, keep_pool, capsys):
        await cli._cmd_search("Ada", "rule-a", 5)

        out = capsys.readouterr()
        assert out.err == ""
        assert "[rule-a]" in out.out
        assert "[rule-b]" not in out.out


# ---------------------------------------------------------------------------
# An outage is not an unknown space
# ---------------------------------------------------------------------------


class TestOutage:
    @pytest.fixture
    def database_away(self, monkeypatch):
        async def _away(*a, **kw):
            raise psycopg.OperationalError("connection refused")

        monkeypatch.setattr(search_mod, "fetch_all", _away)

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("post", "/api/search", {"query": "Ada", "spaces": ["rule-a", "nope"]}),
            ("get", "/api/chunks?space=nope", None),
            ("get", "/api/graph/entities?space=nope", None),
        ],
    )
    async def test_rest_says_503(self, client, auth_headers, database_away, method, path, body):
        r = await client.request(method, path, json=body, headers=auth_headers)

        assert r.status_code == 503, r.text
        assert "unknown_spaces" not in r.text

    async def test_mcp_names_no_space(self, database_away):
        for tool, arguments in (
            ("recall", {"query": "Ada", "spaces": ["rule-a", "nope"]}),
            ("list_memories", {"space": "nope"}),
        ):
            result = await _call(tool, arguments)

            assert result.is_error is True
            assert _text(result).endswith("The database is not available. Try again later.")
            assert "nope" not in _text(result)
            assert "unknown_spaces" not in _text(result)


# ---------------------------------------------------------------------------
# A search next to the first write to a space, both finish orders
# ---------------------------------------------------------------------------


class TestBothFinishOrders:
    @staticmethod
    def _hold_the_space_insert(monkeypatch):
        reached, go = asyncio.Event(), asyncio.Event()
        real = spaces_mod.execute_returning

        async def _held(*a, **kw):
            reached.set()
            await go.wait()
            return await real(*a, **kw)

        monkeypatch.setattr(spaces_mod, "execute_returning", _held)
        return reached, go

    async def test_the_search_ends_first(self, client, auth_headers, monkeypatch):
        reached, go = self._hold_the_space_insert(monkeypatch)
        write = asyncio.create_task(
            client.post(
                "/api/ingest/text",
                json={"text": "Ada in the new space", "space": "rule-new"},
                headers=auth_headers,
            )
        )
        await asyncio.wait_for(reached.wait(), 10)

        found = await client.post(
            "/api/search", json={"query": "Ada", "spaces": ["rule-new"]}, headers=auth_headers
        )
        go.set()

        assert found.json()["unknown_spaces"] == ["rule-new"]
        assert found.json()["results"] == []
        assert (await write).status_code == 200

    async def test_the_write_ends_first(self, client, auth_headers, monkeypatch):
        _reached, go = self._hold_the_space_insert(monkeypatch)
        go.set()
        write = await client.post(
            "/api/ingest/text",
            json={"text": "Ada in the new space", "space": "rule-new"},
            headers=auth_headers,
        )

        found = await client.post(
            "/api/search", json={"query": "Ada", "spaces": ["rule-new"]}, headers=auth_headers
        )

        assert write.status_code == 200
        assert found.json()["unknown_spaces"] == []
        assert _spaces_of(found.json()) == {"rule-new"}

    async def test_the_same_unknown_search_twice_creates_nothing(self, client, auth_headers):
        body = {"query": "Ada", "spaces": ["rule-new"]}
        first = await client.post("/api/search", json=body, headers=auth_headers)
        second = await client.post("/api/search", json=body, headers=auth_headers)

        assert first.json()["unknown_spaces"] == second.json()["unknown_spaces"] == ["rule-new"]
        names = {r["name"] for r in await fetch_all("SELECT name FROM memory_spaces")}
        assert "rule-new" not in names


class TestLog:
    async def test_an_unknown_name_is_not_logged(self, client, auth_headers, caplog):
        with caplog.at_level(logging.INFO):
            body = {"query": "Ada", "spaces": ["SECRET-SPACE-NAME"]}
            await client.post("/api/search", json=body, headers=auth_headers)
            await _recall(spaces=["SECRET-SPACE-NAME"])
            await _list(space="SECRET-SPACE-NAME")

        ours = [r for r in caplog.records if r.name.startswith(("memory_vault", "mcp.memory"))]
        assert "SECRET-SPACE-NAME" not in "\n".join(r.getMessage() for r in ours)


class TestNewSpaceRuleIsWrittenDown:
    def test_the_tool_descriptions_state_it(self):
        for tool in (mcp_server.recall, mcp_server.list_memories):
            text = " ".join(tool.__doc__.split())
            assert "unknown_spaces" in text
            assert "refused" in text

"""
Graph writes, moves and paging keep data whole.

Regression tests for six faults:

- two graph writes that name the same entities in a different order deadlocked
  and one memory silently ended with no graph links;
- a move onto a space that already held the same text failed with a raw
  database error;
- a memory that names a thing in two letter cases got an edge to itself;
- two moves of one memory at the same moment doubled its graph;
- paging a list of one imported file repeated some memories and skipped others;
- a memory moved while its entities were still being extracted ended up with
  graph links in the space it came from.

The timing tests are driven by locks, never by sleeps (see
test_graph_lock_order.py for the helpers).
"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from memory_vault.extraction.graph_writer import _write_once, write_graph_for_chunk
from memory_vault.extraction.spacy_extractor import (
    Entity,
    Relationship,
    extract_entities,
    extract_relationships,
)
from memory_vault.mcp import server as mcp_server
from memory_vault.models.db import execute_query, fetch_all, fetch_one
from memory_vault.services import spaces
from memory_vault.services.ingestion import ingest_text
from memory_vault.services.spaces import delete_space, ensure_space, move_chunk
from tests.test_graph_lock_order import (
    _ent,
    _entity,
    _run_all,
    _wait_until_blocked,
)
from tests.test_graph_lock_order import scene as _scene_fixture

scene = _scene_fixture

pytestmark = pytest.mark.asyncio

ADA = "Ada Lovelace worked with Charles Babbage at Microsoft in London."


async def _count(sql: str, params: tuple = ()) -> int:
    return int((await fetch_one(sql, params))["n"])


async def _mentions(chunk_id: str) -> int:
    return await _count(
        "SELECT COUNT(*) AS n FROM entity_mentions WHERE chunk_id = %s", (chunk_id,)
    )


async def _relationships(chunk_id: str) -> int:
    return await _count("SELECT COUNT(*) AS n FROM relationships WHERE chunk_id = %s", (chunk_id,))


async def _mentions_in_space(chunk_id: str, space_id: int) -> int:
    return await _count(
        """SELECT COUNT(*) AS n FROM entity_mentions m
           JOIN entities e ON e.id = m.entity_id
           WHERE m.chunk_id = %s AND e.space_id = %s""",
        (chunk_id, space_id),
    )


async def _space_of(chunk_id: str) -> str:
    row = await fetch_one(
        "SELECT ms.name FROM chunks c JOIN memory_spaces ms ON ms.id = c.space_id WHERE c.id = %s",
        (chunk_id,),
    )
    return row["name"]


async def _chunk_in(space_id: int, content: str = "a memory") -> str:
    row = await fetch_one(
        "INSERT INTO chunks (space_id, content, chunk_index) VALUES (%s, %s, 0) RETURNING id",
        (space_id, content),
    )
    return str(row["id"])


def _no_failure_logged(caplog) -> None:
    failures = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert not failures, f"the graph write logged a failure: {failures}"


# ---------------------------------------------------------------------------
# Entity order
# ---------------------------------------------------------------------------


class TestWritersWithOppositeEntityOrder:
    async def test_two_writers_naming_ten_entities_in_opposite_order_keep_every_link(self, caplog):
        space_id = await ensure_space("do-order")
        with caplog.at_level(logging.ERROR):
            for run in range(30):
                names = [f"Ent{run}x{i:02d}" for i in range(10)]
                forward = [_ent(n, i * 20) for i, n in enumerate(names)]
                backward = [_ent(n, i * 20) for i, n in enumerate(reversed(names))]
                c1 = await _chunk_in(space_id, f"forward {run}")
                c2 = await _chunk_in(space_id, f"backward {run}")

                await _run_all(
                    write_graph_for_chunk(c1, space_id, forward, []),
                    write_graph_for_chunk(c2, space_id, backward, []),
                )

                assert (await _mentions(c1), await _mentions(c2)) == (10, 10), f"run {run}"
        _no_failure_logged(caplog)

    async def test_two_concurrent_remember_calls_with_twenty_new_names_keep_every_link(
        self, monkeypatch, caplog
    ):
        """The real path: MCP `remember`, with the extractor's answer fixed at
        the boundary so that the two calls name the same 20 things in opposite
        order."""
        from memory_vault.services import ingestion

        def fake_extract(text: str):
            tag = text.split()[0]
            names = [f"{tag[:4]}Person{i:02d}" for i in range(20)]
            if text.endswith("rev"):
                names.reverse()
            return [Entity(n, "Person", i * 30, i * 30 + 10) for i, n in enumerate(names)]

        monkeypatch.setattr(ingestion, "extract_entities", fake_extract)
        monkeypatch.setattr(ingestion, "extract_relationships", lambda e, t: [])

        with caplog.at_level(logging.ERROR):
            for round_no in range(5):
                tag = f"r{round_no}"
                await ensure_space(f"do-mcp-{round_no}")
                a, b = await asyncio.gather(
                    mcp_server.remember(f"{tag} names in order fwd", space=f"do-mcp-{round_no}"),
                    mcp_server.remember(f"{tag} names in order rev", space=f"do-mcp-{round_no}"),
                )
                ids = [json.loads(a)["chunk_id"], json.loads(b)["chunk_id"]]
                assert [await _mentions(i) for i in ids] == [20, 20], f"round {round_no}"
        _no_failure_logged(caplog)


# ---------------------------------------------------------------------------
# Move onto a duplicate
# ---------------------------------------------------------------------------


class TestMoveOntoTheSameText:
    async def _two_copies(self, text: str):
        await ensure_space("dup-a")
        await ensure_space("dup-b")
        in_b = json.loads(await mcp_server.remember(text, space="dup-b"))["chunk_id"]
        in_a = json.loads(await mcp_server.remember(text, space="dup-a"))["chunk_id"]
        return in_b, in_a

    async def test_rest_answers_409_and_the_memory_stays(self, client, auth_headers):
        in_b, _ = await self._two_copies("Grace Hopper met Alan Turing in Paris.")
        before = await _mentions(in_b)

        r = await client.post(
            f"/api/chunks/{in_b}/move", json={"target_space": "dup-a"}, headers=auth_headers
        )

        assert r.status_code == 409, r.text
        assert r.json()["detail"] == "This text already exists in space dup-a"
        assert await _space_of(in_b) == "dup-b"
        assert await _mentions(in_b) == before > 0

    async def test_rest_answers_409_when_the_copy_is_forgotten(self, client, auth_headers):
        in_b, in_a = await self._two_copies("Grace Hopper met Alan Turing in Paris.")
        forgotten = await client.delete(f"/api/chunks/{in_a}", headers=auth_headers)
        assert forgotten.status_code == 200

        r = await client.post(
            f"/api/chunks/{in_b}/move", json={"target_space": "dup-a"}, headers=auth_headers
        )

        assert r.status_code == 409, r.text
        assert await _space_of(in_b) == "dup-b"

    async def test_mcp_gives_a_clear_message_without_database_text(self):
        in_b, _ = await self._two_copies("Grace Hopper met Alan Turing in Paris.")

        with pytest.raises(ToolError) as refused:
            await mcp_server.move_memory(in_b, "dup-a")

        assert str(refused.value) == "This text already exists in space dup-a"
        assert await _space_of(in_b) == "dup-b"

    async def test_a_file_part_moved_onto_a_space_with_the_same_file_is_refused(
        self, client, auth_headers
    ):
        a = await ensure_space("dup-fa")
        b = await ensure_space("dup-fb")
        meta = json.dumps({"source_file": "notes.md", "content_hash": "abc123"})
        ids = []
        for space_id in (b, a):
            row = await fetch_one(
                """INSERT INTO chunks (space_id, content, chunk_index, metadata)
                   VALUES (%s, 'part one', 3, %s::jsonb) RETURNING id""",
                (space_id, meta),
            )
            ids.append(str(row["id"]))

        r = await client.post(
            f"/api/chunks/{ids[0]}/move", json={"target_space": "dup-fa"}, headers=auth_headers
        )

        assert r.status_code == 409, r.text
        assert await _space_of(ids[0]) == "dup-fb"

    async def test_a_refused_move_logs_the_id_as_the_database_has_it(self, caplog):
        in_b, _ = await self._two_copies("Grace Hopper met Alan Turing in Paris.")

        with caplog.at_level(logging.INFO, logger="memory_vault.services.spaces"):
            with pytest.raises(spaces.DuplicateInSpace):
                await move_chunk(in_b.upper(), "dup-a")

        refused = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
        assert len(refused) == 1
        assert in_b in refused[0]
        assert in_b.upper() not in refused[0]

    async def test_the_service_raises_a_named_error(self):
        in_b, _ = await self._two_copies("Grace Hopper met Alan Turing in Paris.")
        with pytest.raises(spaces.DuplicateInSpace):
            await move_chunk(in_b, "dup-a")


# ---------------------------------------------------------------------------
# Self-edge
# ---------------------------------------------------------------------------


class TestNoEdgeFromAnEntityToItself:
    def test_the_extractor_does_not_pair_two_casings_of_one_name(self):
        text = "Alice Smith met alice smith and Bob Jones at Acme Corp."
        entities = [
            Entity("Alice Smith", "Person", 0, 11),
            Entity("alice smith", "Person", 16, 27),
            Entity("Bob Jones", "Person", 32, 41),
        ]

        pairs = {
            frozenset((r.source_name.lower(), r.target_name.lower()))
            for r in extract_relationships(entities, text)
        }

        assert frozenset(("alice smith",)) not in pairs
        assert pairs == {
            frozenset(("alice smith", "bob jones")),
        }

    async def test_the_writer_skips_a_pair_that_resolves_to_one_entity(self):
        space_id = await ensure_space("se-writer")
        chunk_id = await _chunk_in(space_id)
        entities = [
            Entity("Alice Smith", "Person", 0, 11),
            Entity("alice smith", "Person", 16, 27),
            Entity("Bob Jones", "Person", 32, 41),
        ]
        rels = [
            Relationship("Alice Smith", "alice smith", "related_to"),
            Relationship("Alice Smith", "Bob Jones", "related_to"),
        ]

        await write_graph_for_chunk(chunk_id, space_id, entities, rels)

        assert (
            await _count(
                "SELECT COUNT(*) AS n FROM relationships WHERE source_entity_id = target_entity_id"
            )
            == 0
        )
        assert await _relationships(chunk_id) == 1

    async def test_stored_text_with_two_casings_has_no_self_edge_in_any_view(
        self, client, auth_headers
    ):
        await ensure_space("se-text")
        await ingest_text(
            "Alice Smith met alice smith and Bob Jones at Acme Corp.", space="se-text"
        )

        assert (
            await _count(
                "SELECT COUNT(*) AS n FROM relationships WHERE source_entity_id = target_entity_id"
            )
            == 0
        )
        rels = (
            await client.get("/api/graph/relationships?space=se-text", headers=auth_headers)
        ).json()
        assert rels["total"] >= 1, "the other relationships are still written"
        assert all(r["source_entity_id"] != r["target_entity_id"] for r in rels["relationships"])
        viz = (await client.get("/api/graph/visualize?space=se-text", headers=auth_headers)).json()
        assert all(e["source"] != e["target"] for e in viz["edges"])


# ---------------------------------------------------------------------------
# Two moves of one memory
# ---------------------------------------------------------------------------


class TestConcurrentMoves:
    @pytest.mark.parametrize("run", [0, 1])
    async def test_two_moves_of_one_memory_move_it_once(self, run):
        await ensure_space(f"mv-src{run}")
        await ensure_space(f"mv-dst{run}")
        chunk_id = await ingest_text(
            f"Ada Lovelace worked with Charles Babbage at Microsoft in London. Run {run}.",
            space=f"mv-src{run}",
        )
        control = await _mentions(chunk_id)
        control_rels = await _relationships(chunk_id)
        assert control >= 3

        results = await _run_all(
            move_chunk(chunk_id, f"mv-dst{run}"), move_chunk(chunk_id, f"mv-dst{run}")
        )

        assert sorted(r["moved"] for r in results) == [False, True], results
        assert await _space_of(chunk_id) == f"mv-dst{run}"
        assert await _mentions(chunk_id) == control
        assert await _relationships(chunk_id) == control_rels
        per_entity = await fetch_all(
            "SELECT COUNT(*) AS n FROM entity_mentions WHERE chunk_id = %s GROUP BY entity_id",
            (chunk_id,),
        )
        assert sum(r["n"] for r in per_entity) == control


# ---------------------------------------------------------------------------
# Paging
# ---------------------------------------------------------------------------


async def _import_a_file(client, auth_headers, space: str, sections: int) -> None:
    body = "\n\n".join(
        f"## Section {i}\n\nPlain note number {i} about topic {i} with words {i * 7} and "
        f"{i * 13}, long enough to stay a part of its own."
        for i in range(sections)
    )
    r = await client.post(
        "/api/ingest/file",
        files={"file": ("big.md", body.encode(), "text/markdown")},
        data={"space": space},
        headers=auth_headers,
    )
    assert r.status_code == 200, r.text


class TestPagingIsStable:
    @pytest.mark.parametrize("sort", ["recent", "importance"])
    @pytest.mark.parametrize("page", [10, 20])
    async def test_paging_one_imported_file_shows_every_memory_once(
        self, client, auth_headers, sort, page
    ):
        await _import_a_file(client, auth_headers, "pg-file", 120)
        total = await _count(
            "SELECT COUNT(*) AS n FROM chunks c JOIN memory_spaces s ON s.id = c.space_id "
            "WHERE s.name = 'pg-file'"
        )
        assert total >= 100, total
        stamps = await _count(
            "SELECT COUNT(DISTINCT c.created_at) AS n FROM chunks c JOIN memory_spaces s "
            "ON s.id = c.space_id WHERE s.name = 'pg-file'"
        )
        assert stamps == 1, "the premise: the whole file shares one timestamp"

        seen: list[str] = []
        for offset in range(0, total, page):
            r = await client.get(
                f"/api/chunks?space=pg-file&limit={page}&offset={offset}&sort={sort}",
                headers=auth_headers,
            )
            seen += [c["chunk_id"] for c in r.json()["chunks"]]

        assert len(seen) == total
        assert len(set(seen)) == total

    async def test_paging_relationships_shows_every_one_once(self, client, auth_headers):
        space_id = await ensure_space("pg-rel")
        chunk_id = await _chunk_in(space_id)
        ids = [await _entity(space_id, f"Node{i:02d}") for i in range(12)]
        for i in ids:
            await execute_query(
                "INSERT INTO entity_mentions (entity_id, chunk_id, start_offset, end_offset) "
                "VALUES (%s, %s, 0, 1)",
                (i, chunk_id),
                commit=True,
            )
        await execute_query(
            """INSERT INTO relationships (source_entity_id, target_entity_id, type, chunk_id)
               SELECT a.id, b.id, 'related_to', %s FROM entities a JOIN entities b ON a.id < b.id
               WHERE a.space_id = %s AND b.space_id = %s""",
            (chunk_id, space_id, space_id),
            commit=True,
        )
        total = await _count(
            "SELECT COUNT(*) AS n FROM relationships WHERE chunk_id = %s", (chunk_id,)
        )
        assert total >= 30

        seen: list[str] = []
        for offset in range(0, total, 10):
            r = await client.get(
                f"/api/graph/relationships?space=pg-rel&limit=10&offset={offset}",
                headers=auth_headers,
            )
            seen += [x["id"] for x in r.json()["relationships"]]

        assert len(seen) == total
        assert len(set(seen)) == total


# ---------------------------------------------------------------------------
# A move during extraction
# ---------------------------------------------------------------------------


async def _control_mentions(space: str) -> int:
    await ensure_space(space)
    return await _mentions(await ingest_text(ADA, space=space))


class TestAMoveDuringExtraction:
    async def test_a_first_extraction_held_back_until_the_move_is_done_writes_nothing_old(
        self, client, auth_headers
    ):
        control = await _control_mentions("mx-control")
        assert control >= 3
        old = await ensure_space("mx-old")
        new = await ensure_space("mx-new")
        chunk_id = await _chunk_in(old, ADA)
        entities = extract_entities(ADA)
        rels = extract_relationships(entities, ADA)

        await move_chunk(chunk_id, "mx-new")
        await write_graph_for_chunk(chunk_id, old, entities, rels)

        assert await _mentions_in_space(chunk_id, old) == 0
        assert await _mentions_in_space(chunk_id, new) == control
        assert await _relationships(chunk_id) > 0
        listed = (await client.get("/api/graph/entities?space=mx-old", headers=auth_headers)).json()
        assert listed["entities"] == []
        await delete_space("mx-old")

    async def test_a_move_that_arrives_while_the_first_extraction_is_writing_waits_for_it(
        self, scene
    ):
        control = await _control_mentions("mw-control")
        old = await ensure_space("mw-old")
        new = await ensure_space("mw-new")
        chunk_id = await _chunk_in(old, ADA)
        entities = extract_entities(ADA)
        existing = str(
            (
                await fetch_one(
                    "INSERT INTO entities (name, type, space_id) VALUES (%s, %s, %s) RETURNING id",
                    (entities[0].name, entities[0].type, old),
                )
            )["id"]
        )
        rels = extract_relationships(entities, ADA)

        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (existing,))
        writer = scene.start(write_graph_for_chunk(chunk_id, old, entities, rels))
        await _wait_until_blocked(scene, 1)
        mover = scene.start(move_chunk(chunk_id, "mw-new"))
        await _wait_until_blocked(scene, 2)  # the move queues behind the writer
        await scene.release()
        outcome = await _run_all(writer, mover)

        assert outcome[0] is None, outcome
        assert isinstance(outcome[1], dict) and outcome[1]["moved"] is True, outcome
        assert await _mentions_in_space(chunk_id, old) == 0
        assert await _mentions_in_space(chunk_id, new) == control
        await delete_space("mw-old")

    async def test_a_normal_store_still_writes_all_its_links(self):
        n = await _control_mentions("mn-control")
        assert n >= 3

    async def test_a_memory_moved_away_and_back_during_one_extraction_is_not_doubled(self):
        control = await _control_mentions("mb-control")
        a = await ensure_space("mb-a")
        b = await ensure_space("mb-b")
        chunk_id = await _chunk_in(a, ADA)
        entities = extract_entities(ADA)
        rels = extract_relationships(entities, ADA)

        await move_chunk(chunk_id, "mb-b")  # its own extraction covers b
        await move_chunk(chunk_id, "mb-a")  # and back: covers a
        # The two extractions started before the moves finish last.
        await write_graph_for_chunk(chunk_id, a, entities, rels)
        await write_graph_for_chunk(chunk_id, b, entities, rels)

        assert await _space_of(chunk_id) == "mb-a"
        assert await _mentions(chunk_id) == control
        assert await _mentions_in_space(chunk_id, b) == 0
        await ensure_space("mb-ctl")
        assert await _relationships(chunk_id) == await _relationships(
            await ingest_text(ADA, space="mb-ctl")
        )


# ---------------------------------------------------------------------------
# Lock order: the move's update of space_id conflicts with the writer's chunk lock
# ---------------------------------------------------------------------------


class TestWriterAndMergeDoNotDeadlock:
    async def test_a_merge_locking_by_id_and_a_writer_naming_by_name_do_not_cycle(self, scene):
        """
        Merge locks its two entities in id order. Here the id order is the
        opposite of the name order, so a writer that locked in name order would
        hold the high id and wait for the low one while the merge held the low
        id and waited for the high one.
        """
        from memory_vault.services.graph import _merge_in_one_transaction
        from tests.test_graph_lock_order import HIGH, LOW

        a_id = await ensure_space("wm-a")
        chunk_id = await _chunk_in(a_id)
        await _entity(a_id, "Alpha", HIGH)
        await _entity(a_id, "Beta", LOW)

        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (HIGH,))
        writer = scene.start(
            write_graph_for_chunk(chunk_id, a_id, [_ent("Alpha"), _ent("Beta", 10)], [])
        )
        await _wait_until_blocked(scene, 1)
        # Below the queue inside the process, so that the merge meets the write
        # at the database, as a merge in another process would.
        merger = scene.start(_merge_in_one_transaction(LOW, HIGH))
        await _wait_until_blocked(scene, 2)
        await scene.release()
        outcome = await _run_all(writer, merger)

        assert outcome[0] is None, f"writer: {outcome[0]!r}"
        assert isinstance(outcome[1], dict), f"merge: {outcome[1]!r}"
        assert await _mentions(chunk_id) == 2


class TestTheWritersChunkLockConflictsWithAMove:
    async def test_a_move_waits_for_a_writer_that_holds_the_chunk(self, scene):
        old = await ensure_space("lc-old")
        await ensure_space("lc-new")
        chunk_id = await _chunk_in(old)
        existing = await _entity(old, "Widget")

        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (existing,))
        writer = scene.start(write_graph_for_chunk(chunk_id, old, [_ent("Widget")], []))
        await _wait_until_blocked(scene, 1)
        mover = scene.start(move_chunk(chunk_id, "lc-new"))
        await _wait_until_blocked(scene, 2)
        await scene.release()
        await _run_all(writer, mover)

        assert await _space_of(chunk_id) == "lc-new"

    async def test_a_writer_that_loses_the_chunk_to_a_move_writes_nothing(self, scene, caplog):
        old = await ensure_space("lw-old")
        await ensure_space("lw-new")
        chunk_id = await _chunk_in(old)

        await scene.hold(
            "UPDATE chunks SET space_id = (SELECT id FROM memory_spaces WHERE name = 'lw-new') "
            "WHERE id = %s",
            (chunk_id,),
        )
        with caplog.at_level(logging.ERROR):
            writer = scene.start(write_graph_for_chunk(chunk_id, old, [_ent("Widget")], []))
            await _wait_until_blocked(scene, 1)
            await scene._conn.commit()  # the move commits; the writer is let through
            await scene.release()
            await _run_all(writer)

        _no_failure_logged(caplog)
        assert await _mentions(chunk_id) == 0


# ---------------------------------------------------------------------------
# Two writers of one memory, and a deadlock the order cannot rule out
# ---------------------------------------------------------------------------


async def _wait_for_lock_waiters(count: int) -> None:
    """Wait until `count` sessions of this database wait for a lock."""
    import psycopg

    from memory_vault.config import settings

    loop = asyncio.get_running_loop()
    deadline = loop.time() + 20
    async with await psycopg.AsyncConnection.connect(
        settings.database_url, autocommit=True
    ) as watcher:
        while True:
            cur = await watcher.execute(
                """SELECT COUNT(*) FROM pg_stat_activity
                   WHERE datname = current_database() AND wait_event_type = 'Lock'"""
            )
            if (await cur.fetchone())[0] >= count:
                return
            assert loop.time() < deadline, f"fewer than {count} sessions ever waited for a lock"
            await asyncio.sleep(0.02)


class TestTwoExtractionsOfOneMemory:
    async def test_two_writers_for_one_memory_and_one_space_write_its_links_once(self, scene):
        """
        Both are past the space row and held at the chunk row. A lock that does
        not conflict with itself would let both through and both would write.
        """
        space_id = await ensure_space("tw-one")
        chunk_id = await _chunk_in(space_id)
        entities = [_ent("Alpha"), _ent("Beta", 10)]

        await scene.hold("SELECT id FROM chunks WHERE id = %s FOR NO KEY UPDATE", (chunk_id,))
        # `_write_once` skips the queue inside the process: both meet at the
        # database, as writes in two processes would.
        w1 = scene.start(_write_once(chunk_id, space_id, entities, []))
        w2 = scene.start(_write_once(chunk_id, space_id, entities, []))
        await _wait_until_blocked(scene, 2)
        await scene.release()
        await _run_all(w1, w2)

        assert await _mentions(chunk_id) == 2


class TestADeadlockBetweenWritersIsRetried:
    async def test_a_deadlock_with_a_session_outside_the_order_is_retried(
        self, scene, caplog, monkeypatch
    ):
        """
        Two graph writes in one space take turns. This deadlock is forced with
        a session that is not part of the lock order: it holds an entity the write needs, and then asks
        for the space row the write holds. Postgres ends the write, and the
        whole write runs again and keeps its links.

        Postgres looks for a deadlock once, `deadlock_timeout` after a session
        starts to wait, and ends the session whose check finds it. So which
        session is ended depends on whose check comes second, and on a busy
        machine that is not always the write. The test fixes it: the asking
        session never checks, and the write checks only after the asker has
        had time to start waiting. Both settings last for one transaction
        only (SET LOCAL), so nothing is left on a pooled connection.
        """
        from memory_vault.extraction import graph_writer

        space_id = await ensure_space("rt-outside")
        chunk_id = await _chunk_in(space_id)
        existing = await _entity(space_id, "Xray")

        original = graph_writer._lock_existing_entities

        async def lock_with_a_late_check(conn, sid, ordered):
            await conn.execute("SET LOCAL deadlock_timeout = '5s'")
            await original(conn, sid, ordered)

        monkeypatch.setattr(graph_writer, "_lock_existing_entities", lock_with_a_late_check)

        await scene.hold("SELECT id FROM entities WHERE id = %s FOR UPDATE", (existing,))
        await scene._conn.execute("SET LOCAL deadlock_timeout = '1h'")  # the asker never checks
        with caplog.at_level(logging.WARNING):
            writer = scene.start(
                write_graph_for_chunk(chunk_id, space_id, [_ent("Alpha"), _ent("Xray", 10)], [])
            )
            await _wait_until_blocked(scene, 1)  # the write waits for Xray
            asker = scene.start(
                scene._conn.execute(
                    "SELECT id FROM memory_spaces WHERE id = %s FOR UPDATE", (space_id,)
                )
            )
            await _wait_until_blocked(scene, 2)  # the asker waits for the write
            await asyncio.wait_for(asker, 30)  # given the row once the write is ended
            await scene.release()
            await asyncio.wait_for(writer, 30)

        assert any(
            "Deadlock in the graph write" in r.getMessage() and "trying again" in r.getMessage()
            for r in caplog.records
        )
        _no_failure_logged(caplog)
        assert await _mentions(chunk_id) == 2

    @pytest.fixture
    def raising(self, monkeypatch):
        from memory_vault.extraction import graph_writer

        calls: list[int] = []

        def install(errors, then_original=True):
            original = graph_writer._lock_existing_entities

            async def seam(conn, sid, ordered):
                calls.append(1)
                if errors and (len(calls) <= len(errors) or not then_original):
                    raise errors[min(len(calls), len(errors)) - 1]
                await original(conn, sid, ordered)

            monkeypatch.setattr(graph_writer, "_lock_existing_entities", seam)
            monkeypatch.setattr(graph_writer, "_backoff", _no_wait, raising=False)
            return calls

        return install

    async def test_a_deadlock_on_the_first_try_is_retried_and_the_links_are_written(
        self, raising, caplog
    ):
        import psycopg.errors

        space_id = await ensure_space("rt-once")
        chunk_id = await _chunk_in(space_id)
        calls = raising([psycopg.errors.DeadlockDetected("deadlock detected")])

        with caplog.at_level(logging.ERROR):
            await write_graph_for_chunk(chunk_id, space_id, [_ent("Alpha")], [])

        assert len(calls) == 2
        _no_failure_logged(caplog)
        assert await _mentions(chunk_id) == 1

    async def test_three_deadlocks_in_a_row_give_up_log_and_keep_the_memory(self, raising, caplog):
        import psycopg.errors

        space_id = await ensure_space("rt-three-tries")
        chunk_id = await _chunk_in(space_id)
        calls = raising(
            [psycopg.errors.DeadlockDetected("deadlock detected")] * 5, then_original=False
        )

        with caplog.at_level(logging.ERROR):
            await write_graph_for_chunk(chunk_id, space_id, [_ent("Alpha")], [])

        assert len(calls) == 3
        assert any("Graph write failed" in r.getMessage() for r in caplog.records)
        assert await _mentions(chunk_id) == 0
        assert await _space_of(chunk_id) == "rt-three-tries"

    async def test_another_error_is_tried_once(self, raising, caplog):
        space_id = await ensure_space("rt-other")
        chunk_id = await _chunk_in(space_id)
        calls = raising([ValueError("not a deadlock")], then_original=False)

        with caplog.at_level(logging.ERROR):
            await write_graph_for_chunk(chunk_id, space_id, [_ent("Alpha")], [])

        assert len(calls) == 1
        assert any("Graph write failed" in r.getMessage() for r in caplog.records)
        assert await _mentions(chunk_id) == 0

    async def test_a_retry_stops_when_the_links_are_there_by_then(self, raising, monkeypatch):
        import psycopg.errors

        from memory_vault.extraction import graph_writer

        space_id = await ensure_space("rt-links")
        chunk_id = await _chunk_in(space_id)
        entity_id = await _entity(space_id, "Alpha")
        raising([psycopg.errors.DeadlockDetected("deadlock detected")])

        async def another_extraction_wrote_them(attempt):
            await execute_query(
                "INSERT INTO entity_mentions (entity_id, chunk_id, start_offset, end_offset) "
                "VALUES (%s, %s, 0, 5)",
                (entity_id, chunk_id),
                commit=True,
            )

        monkeypatch.setattr(graph_writer, "_backoff", another_extraction_wrote_them, raising=False)
        await write_graph_for_chunk(chunk_id, space_id, [_ent("Alpha")], [])

        assert await _mentions(chunk_id) == 1

    async def test_a_retry_writes_nothing_when_the_memory_moved_away_by_then(
        self, raising, monkeypatch
    ):
        import psycopg.errors

        from memory_vault.extraction import graph_writer

        space_id = await ensure_space("rt-moved")
        other = await ensure_space("rt-moved-to")
        chunk_id = await _chunk_in(space_id)
        raising([psycopg.errors.DeadlockDetected("deadlock detected")])

        async def moved(attempt):
            await execute_query(
                "UPDATE chunks SET space_id = %s WHERE id = %s", (other, chunk_id), commit=True
            )

        monkeypatch.setattr(graph_writer, "_backoff", moved, raising=False)
        await write_graph_for_chunk(chunk_id, space_id, [_ent("Alpha")], [])

        assert await _mentions(chunk_id) == 0


async def _no_wait(attempt: int) -> None:
    return None

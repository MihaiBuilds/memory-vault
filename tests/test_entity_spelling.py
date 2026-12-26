"""
An entity in the graph keeps the spelling it was stored with first.

Entity identity ignores letter case, so later memories that spell the name
another way add mentions and leave the name as it is.
"""

from __future__ import annotations

import asyncio

import psycopg
import pytest
import pytest_asyncio

from memory_vault.config import settings
from memory_vault.extraction.graph_writer import write_graph_for_chunk
from memory_vault.extraction.spacy_extractor import Entity
from memory_vault.models.db import close_pool, fetch_all, fetch_one, init_pool
from memory_vault.services.spaces import ensure_space

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def own_pool(monkeypatch):
    """A pool of this test's own loop, with room for writes that really overlap."""
    monkeypatch.setattr("memory_vault.models.db._pool", None)
    await init_pool(min_size=4, max_size=8)
    yield
    await close_pool()


def _person(name: str, start: int = 0) -> Entity:
    return Entity(name=name, type="Person", start=start, end=start + len(name))


async def _chunk(space_id: int) -> str:
    row = await fetch_one(
        "INSERT INTO chunks (space_id, content, chunk_index) VALUES (%s, 'x', 0) RETURNING id",
        (space_id,),
    )
    return str(row["id"])


async def _write(space_id: int, *entities: Entity) -> None:
    await write_graph_for_chunk(await _chunk(space_id), space_id, list(entities), [])


async def _names(space_id: int) -> list[tuple[str, int]]:
    rows = await fetch_all(
        """SELECT e.name, count(m.entity_id) AS n FROM entities e
           LEFT JOIN entity_mentions m ON m.entity_id = e.id
           WHERE e.space_id = %s GROUP BY e.id, e.name ORDER BY e.name""",
        (space_id,),
    )
    return [(r["name"], r["n"]) for r in rows]


@pytest.mark.usefixtures("own_pool")
class TestTheFirstSpellingStays:
    async def test_later_memories_do_not_change_it(self):
        space_id = await ensure_space("es-later")

        for name in ("Alice Smith", "alice smith", "ALICE SMITH"):
            await _write(space_id, _person(name))

        assert await _names(space_id) == [("Alice Smith", 3)]

    async def test_of_two_new_spellings_in_one_memory_the_first_wins(self):
        space_id = await ensure_space("es-one")

        await _write(space_id, _person("Alice Smith"), _person("ALICE SMITH", 40))

        assert await _names(space_id) == [("Alice Smith", 2)]

    async def test_a_merge_keeps_the_name_of_the_winner(self, client, auth_headers):
        space_id = await ensure_space("es-merge")
        await _write(space_id, _person("Alice Smith"), _person("Alicia", 40))
        ids = {
            r["name"]: str(r["id"])
            for r in await fetch_all(
                "SELECT id, name FROM entities WHERE space_id = %s", (space_id,)
            )
        }
        r = await client.post(
            "/api/graph/entities/merge",
            json={"winner_id": ids["Alice Smith"], "loser_id": ids["Alicia"]},
            headers=auth_headers,
        )
        assert r.status_code == 200, r.text

        await _write(space_id, _person("alice smith"))

        assert await _names(space_id) == [("Alice Smith", 3)]

    async def test_two_first_memories_at_once_make_one_entity(self):
        for round_no in range(10):
            space_id = await ensure_space(f"es-pair-{round_no}")

            await asyncio.gather(
                _write(space_id, _person("Alice Smith")),
                _write(space_id, _person("alice smith")),
            )

            names = await _names(space_id)
            assert len(names) == 1 and names[0][1] == 2, names
            assert names[0][0] in ("Alice Smith", "alice smith")

    @pytest.mark.parametrize("first_commits,kept", [(True, "Alice Smith"), (False, "alice smith")])
    async def test_the_spelling_committed_first_stays(self, first_commits, kept):
        """Another session holds the first spelling, not yet committed."""
        space_id = await ensure_space(f"es-held-{int(first_commits)}")
        async with await psycopg.AsyncConnection.connect(settings.database_url) as other:
            await other.execute(
                "INSERT INTO entities (name, type, space_id) VALUES ('Alice Smith', 'Person', %s)",
                (space_id,),
            )
            writing = asyncio.create_task(_write(space_id, _person("alice smith")))
            for _ in range(500):
                row = await fetch_one(
                    """SELECT count(*) AS n FROM pg_stat_activity
                       WHERE datname = current_database() AND wait_event_type = 'Lock'"""
                )
                if row["n"]:
                    break
                await asyncio.sleep(0.02)
            assert row["n"], "the writer never waited"
            if first_commits:
                await other.commit()
            else:
                await other.rollback()
            await writing

        assert await _names(space_id) == [(kept, 1)]

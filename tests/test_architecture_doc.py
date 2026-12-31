"""ARCHITECTURE.md names what the code has: the lines that had drifted (#300)."""

from __future__ import annotations

from pathlib import Path

import pytest

TEXT = (Path(__file__).resolve().parent.parent / "ARCHITECTURE.md").read_text()


@pytest.mark.parametrize(
    "needle",
    [
        "as of **v1.8.2**",
        "│  schedules ",
        "`010_schedules.sql`",
        "`expires_at`",
        "`3 × limit`",
        "`0.5/(k+rank)`",
        "k = RRF_K",
        "100 nodes by default, at most 500",
        "`/api/chunks/{id}/move`",
        "`/api/graph/entities/merge`",
        "`/api/ingest/files`",
        "`/api/search/quality`",
        "`/api/spaces/{name}`",
        "`/api/mcp/sse`",
        "`/api/mcp/http`",
        "spaces: list[str] = None, since: str = None",
        'source="mcp", speaker="assistant"',
        "`purge_forgotten`",
        "deletes nothing",
        "`move_memory`",
        "`list_memories`",
        "memory-vault warm-index",
        "memory-vault purge-forgotten",
        "memory-vault schedule add / list / remove",
        "memory-vault scheduler",
        "--expires-in-days",
        "three services: `db`, `app`, and the opt-in `scheduler`",
        "ghcr.io/mihaibuilds/memory-vault:<version>",
        "`node:26-slim`",
        "`python:3.13-slim`",
    ],
)
def test_the_corrected_text_is_there(needle):
    assert needle in TEXT


@pytest.mark.parametrize(
    "stale",
    [
        "as it ships in **v1.0**",
        "run automatically on first start",
        "take top 50",
        "top K (default K=20)",
        "max 500 nodes by default",
        "no HTTP, no ports",
        "image: memory-vault-app:latest",
        "Node 20 builder",
        "Python 3.11 runtime",
        "defines two services",
    ],
)
def test_the_wrong_text_is_gone(stale):
    assert stale not in TEXT

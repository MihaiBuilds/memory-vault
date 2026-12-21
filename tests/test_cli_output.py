"""
Stored text printed by `memory-vault search` and `memory-vault space list`.

A memory, its source and a space description are text somebody stored, and a
terminal acts on escape sequences and on characters that reorder what follows.
Both commands print them through `printable()`, as `schedule list` does.
"""

from __future__ import annotations

import argparse

import pytest

from memory_vault import cli
from memory_vault.mcp import server as mcp
from memory_vault.models import db as db_mod
from memory_vault.models.db import execute_query

ESC_TITLE = "\x1b]0;x\x07"  # ESC ] 0 ; x BEL: sets the terminal's window title
RLO = "\u202e"  # right-to-left override


@pytest.fixture
def keep_pool_open(monkeypatch):
    """The commands close the pool in `finally`; the suite shares one session pool."""

    async def _noop():
        return None

    monkeypatch.setattr(db_mod, "close_pool", _noop)


def _assert_no_terminal_tricks(out: str) -> None:
    assert "\x1b" not in out, "an escape sequence reached the terminal"
    assert "\x07" not in out
    assert RLO not in out


class TestSearchOutput:
    async def test_content_preview_and_source_are_printable(self, keep_pool_open, capsys):
        await mcp.remember(
            text=f"quartz pineapple lighthouse {ESC_TITLE} reading{RLO} notes",
            source=f"notes{ESC_TITLE}{RLO}.md",
        )

        await cli._cmd_search("quartz pineapple lighthouse", None, 5)

        out = capsys.readouterr().out
        assert "quartz pineapple lighthouse" in out, "the result should still be listed"
        _assert_no_terminal_tricks(out)


class TestSpaceListOutput:
    async def test_name_and_description_are_printable(self, keep_pool_open, capsys):
        await execute_query(
            "INSERT INTO memory_spaces (name, description) VALUES (%s, %s)",
            (f"odd{RLO}name", f"about {ESC_TITLE} things{RLO}"),
        )

        await cli._cmd_space(argparse.Namespace(command="space", space_cmd="list"))

        out = capsys.readouterr().out
        assert "odd?name" in out, "the space should still be listed"
        _assert_no_terminal_tricks(out)

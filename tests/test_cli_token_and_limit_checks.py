"""
`token create`, `token list` and `search --limit` give a message, never a traceback.

A token with a far-future expiry used to make `token list` fail for every
token; a huge `--expires-in-days` and `search --limit -1` ended in a traceback;
a token name could carry terminal escapes. The expiry is capped, the list
shows an expiry the database holds as text, names print as visible text, and a
limit out of range is refused with a message.
"""

from __future__ import annotations

import argparse

import pytest

from memory_vault import cli
from memory_vault.models import db as db_mod
from memory_vault.models.db import execute_query, fetch_all

ESC = "\x1b"


@pytest.fixture
def keep_pool_open(monkeypatch):
    """The commands close the pool in `finally`; the suite shares one session pool."""

    async def _noop():
        return None

    monkeypatch.setattr(db_mod, "close_pool", _noop)


def _create(days, name="far"):
    return argparse.Namespace(command="token", token_cmd="create", name=name, expires_in_days=days)


def _list():
    return argparse.Namespace(command="token", token_cmd="list")


async def _token_names() -> list[str]:
    return [r["name"] for r in await fetch_all("SELECT name FROM api_tokens")]


class TestExpiryCap:
    def test_the_cap_is_ten_years(self):
        assert cli.MAX_TOKEN_EXPIRY_DAYS == 3650

    @pytest.mark.parametrize("days", [99_999_999, 99_999_999_999, 3651])
    async def test_a_value_over_the_cap_is_refused_with_a_message(
        self, keep_pool_open, capsys, days
    ):
        with pytest.raises(SystemExit) as exit_info:
            await cli._cmd_token(_create(days))

        assert exit_info.value.code == 1
        assert "3650" in capsys.readouterr().out
        assert await _token_names() == []

    async def test_a_value_at_the_cap_is_accepted_and_listed(self, keep_pool_open, capsys):
        await cli._cmd_token(_create(3650))
        capsys.readouterr()

        await cli._cmd_token(_list())

        assert "far" in capsys.readouterr().out
        assert await _token_names() == ["far"]


class TestListWithAnExpiryBeyondTheYear9999:
    async def test_every_token_is_still_listed_and_the_expiry_is_shown_as_text(
        self, keep_pool_open, capsys
    ):
        await execute_query(
            "INSERT INTO api_tokens (name, token_hash, token_prefix, expires_at) VALUES "
            "('normal', 'h1', 'mv_aaaaaaaa', NULL), "
            "('farfuture', 'h2', 'mv_bbbbbbbb', '275000-01-01 00:00:00+00')"
        )

        await cli._cmd_token(_list())

        out = capsys.readouterr().out
        assert "normal" in out
        assert "farfuture" in out
        far_line = next(line for line in out.splitlines() if "farfuture" in line)
        assert "275000-01-01" in far_line
        assert "active" in far_line


class TestNamesInTheList:
    async def test_escapes_and_line_breaks_print_as_visible_text_in_one_row(
        self, keep_pool_open, capsys
    ):
        await execute_query(
            "INSERT INTO api_tokens (name, token_hash, token_prefix) VALUES (%s, 'h1', 'mv_aaaaaaaa')",
            (f"red{ESC}[31mname\nsecond line",),
        )

        await cli._cmd_token(_list())

        out = capsys.readouterr().out
        assert ESC not in out
        assert "red?[31mname?second line" in out
        assert len(out.strip().splitlines()) == 2, "a header and one row; the table is not broken"

    async def test_it_uses_the_same_helper_as_space_list(self):
        import inspect

        from memory_vault.scheduler.schedules import printable

        assert "printable" in inspect.getsource(cli._cmd_token)
        assert "printable" in inspect.getsource(cli._cmd_space)
        assert printable(f"a{ESC}b") == "a?b"


class TestSearchLimit:
    @pytest.mark.parametrize("limit", [-1, 0, 51, 10**12])
    async def test_a_limit_out_of_range_is_refused_with_a_message(
        self, keep_pool_open, capsys, limit
    ):
        with pytest.raises(SystemExit) as exit_info:
            await cli._cmd_search("anything", None, limit)

        assert exit_info.value.code == 1
        out = capsys.readouterr().out
        assert "--limit" in out
        assert "1" in out and "50" in out

    async def test_the_edges_are_accepted(self, keep_pool_open, capsys):
        for limit in (1, 50):
            await cli._cmd_search("anything", None, limit)

        assert "Search:" in capsys.readouterr().out

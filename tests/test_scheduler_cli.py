"""
`memory-vault schedule add | list | remove`.

Schedules are created from the command line only. Every refusal exits 1 and
writes no row.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime

import pytest

from memory_vault import cli
from memory_vault.models import db as db_mod
from memory_vault.models.db import execute_query, fetch_all
from memory_vault.scheduler import schedules
from memory_vault.scheduler.schedules import ScheduleError

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
async def _clean_schedules():
    await execute_query("DELETE FROM schedules")
    yield
    await execute_query("DELETE FROM schedules")


@pytest.fixture
def keep_pool_open(monkeypatch):
    """The CLI closes the pool in `finally`; the suite shares one session pool."""

    async def _noop():
        return None

    monkeypatch.setattr(db_mod, "close_pool", _noop)


async def _names() -> list[str]:
    return [r["name"] for r in await fetch_all("SELECT name FROM schedules ORDER BY name")]


def _add_args(name="nightly", cron="0 3 * * *", op="purge-forgotten", older_than=None):
    return argparse.Namespace(
        command="schedule",
        schedule_cmd="add",
        name=name,
        cron=cron,
        op=op,
        older_than=older_than,
    )


class TestPrintable:
    @pytest.mark.parametrize(
        "char",
        ["\u202e", "\u200b", "\u200d", "\ufeff", "\u00ad", "\u2028", "\u2029"],
        ids=["rlo", "zwsp", "zwj", "bom", "soft-hyphen", "line-sep", "para-sep"],
    )
    def test_format_and_separator_characters_become_a_question_mark(self, char):
        assert schedules.printable(f"a{char}b") == "a?b"

    @pytest.mark.parametrize("text", ["\u00e9", "\u00fc", "\u00df", "\u65e5\u672c", "plain"])
    def test_ordinary_text_is_unchanged(self, text):
        assert schedules.printable(text) == text

    def test_control_characters_still_become_a_question_mark(self):
        assert schedules.printable("a\x1b[31m\x9bb\x7f") == "a?[31m?b?"


class TestAdd:
    async def test_stores_the_row_with_the_next_fire_time(self):
        row = await schedules.add_schedule("nightly", "0 3 * * *", "purge-forgotten", None, now=NOW)

        assert row["name"] == "nightly"
        assert row["next_run_at"] == datetime(2026, 1, 2, 3, 0, tzinfo=UTC)
        assert row["enabled"] is True
        assert row["arguments"] == {}

    async def test_older_than_is_stored_as_an_argument(self):
        row = await schedules.add_schedule("weekly", "0 3 * * 0", "purge-forgotten", "14", now=NOW)

        assert row["arguments"] == {"older_than_days": 14}

    @pytest.mark.parametrize(
        ("cron", "operation", "older_than"),
        [
            ("not a cron", "purge-forgotten", None),
            ("* * * * * *", "purge-forgotten", None),
            ("0 0 30 2 *", "purge-forgotten", None),
            ("0 3 * * *", "shell", None),
            ("0 3 * * *", "purge-forgotten", "6"),
            ("0 3 * * *", "purge-forgotten", "0"),
            ("0 3 * * *", "purge-forgotten", "-5"),
            ("0 3 * * *", "purge-forgotten", "3651"),
            ("0 3 * * *", "purge-forgotten", "seven"),
            ("0 3 * * *", "purge-forgotten", "7.5"),
            ("0 3 * * *", "purge-forgotten", ""),
            ("0 3 * * *", "warm-index", "30"),
        ],
    )
    async def test_refuses_and_writes_nothing(self, cron, operation, older_than):
        with pytest.raises(ScheduleError):
            await schedules.add_schedule("bad", cron, operation, older_than, now=NOW)

        assert await _names() == []

    @pytest.mark.parametrize("name", ["", "Upper", "-lead", "has space", "x" * 65, "a_b", "é"])
    async def test_refuses_bad_names(self, name):
        with pytest.raises(ScheduleError):
            await schedules.add_schedule(name, "0 3 * * *", "warm-index", None, now=NOW)

        assert await _names() == []

    async def test_a_64_character_name_is_allowed(self):
        await schedules.add_schedule("a" * 64, "0 3 * * *", "warm-index", None, now=NOW)

        assert await _names() == ["a" * 64]

    async def test_a_duplicate_name_is_refused(self):
        await schedules.add_schedule("dup", "0 3 * * *", "warm-index", None, now=NOW)

        with pytest.raises(ScheduleError, match="already exists"):
            await schedules.add_schedule("dup", "0 4 * * *", "warm-index", None, now=NOW)

        assert await _names() == ["dup"]


class TestList:
    async def test_shows_the_purge_age_default_for_a_purge_with_no_argument(self):
        await schedules.add_schedule("nightly", "0 3 * * *", "purge-forgotten", None, now=NOW)

        [row] = await schedules.list_schedules()

        assert row["purge_age_days"] == 30

    async def test_shows_the_configured_age_and_no_age_for_warm_index(self):
        await schedules.add_schedule("weekly", "0 3 * * 0", "purge-forgotten", "14", now=NOW)
        await schedules.add_schedule("warm", "0 4 * * *", "warm-index", None, now=NOW)

        rows = {r["name"]: r for r in await schedules.list_schedules()}

        assert rows["weekly"]["purge_age_days"] == 14
        assert rows["warm"]["purge_age_days"] is None

    async def test_a_tampered_age_is_shown_as_is_rather_than_hidden(self):
        await schedules.add_schedule("nightly", "0 3 * * *", "purge-forgotten", None, now=NOW)
        await execute_query("""UPDATE schedules SET arguments = '{"older_than_days": 0}'::jsonb""")

        [row] = await schedules.list_schedules()

        assert row["purge_age_days"] == 0


class TestRemove:
    async def test_removes_an_existing_schedule(self):
        await schedules.add_schedule("gone", "0 3 * * *", "warm-index", None, now=NOW)

        assert await schedules.remove_schedule("gone") is True
        assert await _names() == []

    async def test_unknown_name_returns_false(self):
        assert await schedules.remove_schedule("nope") is False


class TestCommandLine:
    async def test_add_prints_confirmation(self, keep_pool_open, capsys):
        await cli._cmd_schedule(_add_args())

        out = capsys.readouterr().out
        assert "nightly" in out
        assert await _names() == ["nightly"]

    @pytest.mark.parametrize(
        "args",
        [
            {"cron": "nope"},
            {"cron": "0 0 30 2 *"},
            {"op": "shell"},
            {"name": "Bad Name"},
            {"older_than": "6"},
            {"older_than": "3651"},
            {"older_than": "abc"},
        ],
    )
    async def test_add_exits_1_and_writes_no_row(self, keep_pool_open, capsys, args):
        with pytest.raises(SystemExit) as exit_info:
            await cli._cmd_schedule(_add_args(**args))

        assert exit_info.value.code == 1
        assert await _names() == []
        assert capsys.readouterr().out.strip(), "the refusal should say why"

    async def test_list_prints_every_column_a_reader_needs(self, keep_pool_open, capsys):
        await schedules.add_schedule("nightly", "0 3 * * *", "purge-forgotten", "14", now=NOW)
        await execute_query(
            """UPDATE schedules SET last_status = 'ok',
                   last_result = '{"purged": 3, "remaining": 9}'::jsonb"""
        )

        await cli._cmd_schedule(argparse.Namespace(command="schedule", schedule_cmd="list"))

        out = capsys.readouterr().out
        for needle in ("nightly", "0 3 * * *", "purge-forgotten", "14", "2026-01-02", "ok", "3"):
            assert needle in out

    async def test_list_prints_no_control_characters_from_stored_values(
        self, keep_pool_open, capsys
    ):
        """
        A row edited with the app credential can hold terminal escape sequences.
        Names are checked at `add`, but `list` prints whatever is in the table.
        """
        await execute_query(
            """INSERT INTO schedules (name, operation, cron_expression, next_run_at,
                                      last_status, last_result)
               VALUES (%s, %s, %s, now(), %s, %s::jsonb)""",
            (
                "evil\x1b[31m-name",
                "purge\x1b]0;title\x07-forgotten",
                "* * * * *\x9b",
                "ok\x1b[2J",
                '{"purged\\u001b[1m": "1\\u007f\\n2"}',
            ),
        )

        await cli._cmd_schedule(argparse.Namespace(command="schedule", schedule_cmd="list"))

        out = capsys.readouterr().out
        assert "evil" in out, "the row should still be listed"
        bad = [c for c in out if (ord(c) < 32 and c != "\n") or 0x7F <= ord(c) <= 0x9F]
        assert bad == [], f"control characters reached the terminal: {bad!r}"
        assert out.count("\n") == 2, "an embedded newline must not forge an extra row"

    async def test_list_replaces_invisible_text_direction_characters(self, keep_pool_open, capsys):
        """U+202E reverses what follows it on screen; a stored name can hold it."""
        await execute_query(
            """INSERT INTO schedules (name, operation, cron_expression, next_run_at)
               VALUES (%s, %s, %s, now())""",
            ("abc\u202edef", "purge-forgotten", "* * * * *"),
        )

        await cli._cmd_schedule(argparse.Namespace(command="schedule", schedule_cmd="list"))

        out = capsys.readouterr().out
        assert "abc?def" in out
        assert "\u202e" not in out

    async def test_list_when_empty_says_so(self, keep_pool_open, capsys):
        await cli._cmd_schedule(argparse.Namespace(command="schedule", schedule_cmd="list"))

        assert "No schedules" in capsys.readouterr().out

    async def test_remove_unknown_name_exits_1(self, keep_pool_open, capsys):
        with pytest.raises(SystemExit) as exit_info:
            await cli._cmd_schedule(
                argparse.Namespace(command="schedule", schedule_cmd="remove", name="nope")
            )

        assert exit_info.value.code == 1

    async def test_remove_known_name_succeeds(self, keep_pool_open, capsys):
        await schedules.add_schedule("gone", "0 3 * * *", "warm-index", None, now=NOW)

        await cli._cmd_schedule(
            argparse.Namespace(command="schedule", schedule_cmd="remove", name="gone")
        )

        assert await _names() == []

    def test_the_parser_wires_the_subcommands(self, monkeypatch):
        """`memory-vault schedule add ...` reaches `_cmd_schedule` with the right fields."""
        seen = {}

        async def _fake(args):
            seen.update(vars(args))

        monkeypatch.setattr(cli, "_cmd_schedule", _fake)
        monkeypatch.setattr(
            "sys.argv",
            [
                "memory-vault",
                "schedule",
                "add",
                "n",
                "--cron",
                "0 3 * * *",
                "--op",
                "purge-forgotten",
                "--older-than",
                "9",
            ],
        )

        cli.main()

        assert seen["name"] == "n"
        assert seen["cron"] == "0 3 * * *"
        assert seen["op"] == "purge-forgotten"
        assert seen["older_than"] == "9"


class TestMigrationNotRun:
    """Without migration 010 there is no `schedules` table. Say what to do, not a traceback."""

    @pytest.fixture
    def table_missing(self, monkeypatch):
        import psycopg.errors

        async def _missing(*args, **kwargs):
            raise psycopg.errors.UndefinedTable('relation "schedules" does not exist')

        for name in ("add_schedule", "remove_schedule", "list_schedules"):
            monkeypatch.setattr(schedules, name, _missing)

    @pytest.mark.parametrize("command", ["add", "list", "remove"])
    async def test_each_command_names_migrate_and_exits_non_zero(
        self, command, table_missing, keep_pool_open, capsys
    ):
        args = argparse.Namespace(
            command="schedule",
            schedule_cmd=command,
            name="nightly",
            cron="0 3 * * *",
            op="purge-forgotten",
            older_than=None,
        )

        with pytest.raises(SystemExit) as exit_info:
            await cli._cmd_schedule(args)

        out = capsys.readouterr()
        assert exit_info.value.code == 1
        assert "memory-vault migrate" in out.out
        assert "Traceback" not in out.out + out.err
        assert out.out.strip().count("\n") == 0, "one line"

    async def test_other_database_errors_are_not_swallowed(self, monkeypatch, keep_pool_open):
        import psycopg.errors

        async def _broken(*args, **kwargs):
            raise psycopg.errors.InsufficientPrivilege("permission denied for table schedules")

        monkeypatch.setattr(schedules, "list_schedules", _broken)

        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            await cli._cmd_schedule(argparse.Namespace(command="schedule", schedule_cmd="list"))

    async def test_the_real_missing_table_gets_the_same_message(
        self, keep_pool_open, capsys, monkeypatch
    ):
        # Hide the real table for the length of the command, and put it back after.
        await execute_query("ALTER TABLE schedules RENAME TO schedules_hidden")
        try:
            with pytest.raises(SystemExit) as exit_info:
                await cli._cmd_schedule(argparse.Namespace(command="schedule", schedule_cmd="list"))
        finally:
            await execute_query("ALTER TABLE schedules_hidden RENAME TO schedules")

        assert exit_info.value.code == 1
        assert "memory-vault migrate" in capsys.readouterr().out

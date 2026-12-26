"""
One migration at a time.

Each test has a database of its own and a folder of small made-up migration
files, so nothing here touches the schema the rest of the suite uses. A second
start is a second call to `run_migrations` on the same pool: it gets its own
connection, and so its own session.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

import memory_vault.models.db as db_module
from memory_vault.config import settings
from memory_vault.scheduler.loop import ADVISORY_LOCK_KEY as SCHEDULER_LOCK_KEY

# Written out here on purpose: a start of another version has to find the same
# lock, so the number must never change.
LOCK_KEY = 0x4D564D4947

RUNS_TABLE = "CREATE TABLE runs (name TEXT, at TIMESTAMPTZ DEFAULT clock_timestamp())"
WAITING = "Another migration is running"


def _run_of(name: str) -> str:
    return f"INSERT INTO runs (name) VALUES ('{name}');"


def _admin(sql: str) -> None:
    with psycopg.connect(make_conninfo(settings.database_url, dbname="postgres")) as conn:
        conn.autocommit = True
        conn.execute(sql)


@pytest.fixture
def scratch_database():
    """The name of an empty database, dropped afterwards."""
    name = f"mv_lock_{uuid.uuid4().hex[:10]}"
    _admin(f'CREATE DATABASE "{name}"')
    yield name
    _admin(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def conninfo(scratch_database):
    return make_conninfo(settings.database_url, dbname=scratch_database)


@pytest.fixture
def migration(tmp_path, monkeypatch):
    """Put a made-up migration file into the folder `run_migrations` reads."""
    folder = tmp_path / "migrations"
    folder.mkdir()
    monkeypatch.setattr(db_module, "MIGRATIONS_DIR", folder)

    def write(name: str, sql: str) -> None:
        (folder / name).write_text(sql)

    return write


@pytest.fixture
async def pool(conninfo, monkeypatch):
    monkeypatch.setattr(db_module, "_pool", None)
    monkeypatch.setattr(db_module, "MIGRATION_RETRY_SECONDS", 0.1, raising=False)
    opened = await db_module.init_pool(min_size=1, max_size=4, conninfo=conninfo)
    yield opened
    await opened.close()


@pytest.fixture
def holder(conninfo):
    """A session that is not ours, for holding the lock and looking around."""
    conn = psycopg.connect(conninfo, autocommit=True)
    yield conn
    conn.close()


def _recorded(holder) -> list[str]:
    if holder.execute("SELECT to_regclass('_migrations')").fetchone()[0] is None:
        return []
    return [r[0] for r in holder.execute("SELECT filename FROM _migrations ORDER BY filename")]


def _ran(holder) -> list[str]:
    return [r[0] for r in holder.execute("SELECT name FROM runs ORDER BY at")]


def _exists(holder, table: str) -> bool:
    return holder.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is not None


def _advisory_locks(holder) -> int:
    return holder.execute(
        """SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database
           WHERE l.locktype = 'advisory' AND d.datname = current_database()"""
    ).fetchone()[0]


def _record_as_another_start(holder, name: str) -> None:
    holder.execute(
        "CREATE TABLE IF NOT EXISTS _migrations "
        "(filename TEXT PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT now())"
    )
    holder.execute("INSERT INTO _migrations (filename) VALUES (%s) ON CONFLICT DO NOTHING", (name,))


async def _until(check, timeout: float = 10.0, what: str = "the situation the test needs"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        await asyncio.sleep(0.05)
    raise AssertionError(f"{what} did not happen")


def _pid_running(holder, fragment: str):
    row = holder.execute(
        """SELECT pid FROM pg_stat_activity
           WHERE datname = current_database() AND state = 'active'
             AND query LIKE %s AND pid <> pg_backend_pid()""",
        (f"%{fragment}%",),
    ).fetchone()
    return row and row[0]


# ---------------------------------------------------------------------------
# Two starts
# ---------------------------------------------------------------------------


async def test_two_starts_at_once_apply_each_file_once(migration, pool, holder):
    migration("000_slow.sql", f"{RUNS_TABLE}; {_run_of('000')} SELECT pg_sleep(1.5);")
    migration("001_next.sql", _run_of("001"))

    await asyncio.gather(db_module.run_migrations(), db_module.run_migrations())

    assert _recorded(holder) == ["000_slow.sql", "001_next.sql"]
    assert _ran(holder) == ["000", "001"]


async def test_after_the_first_commits_a_file_the_second_never_runs_it_again(
    migration, pool, holder, capsys
):
    migration("010_table.sql", RUNS_TABLE)
    await db_module.run_migrations()
    migration("011_slow.sql", f"{_run_of('011')} SELECT pg_sleep(1.5);")
    # Writes its row only if 011 is recorded by the time it runs.
    migration(
        "012_after.sql",
        "INSERT INTO runs (name) SELECT '012' FROM _migrations WHERE filename = '011_slow.sql';",
    )

    first = asyncio.create_task(db_module.run_migrations())
    await _until(lambda: _pid_running(holder, "pg_sleep"))
    await asyncio.gather(first, db_module.run_migrations())

    assert WAITING in capsys.readouterr().out, "the two did not overlap"
    assert _ran(holder) == ["011", "012"]
    assert _recorded(holder) == ["010_table.sql", "011_slow.sql", "012_after.sql"]


async def test_when_the_first_dies_in_a_file_the_second_applies_it_and_the_next(
    migration, pool, holder, capsys
):
    migration("010_table.sql", RUNS_TABLE)
    await db_module.run_migrations()
    migration("011_slow.sql", f"{_run_of('011')} SELECT pg_sleep(1.5);")
    migration(
        "012_after.sql",
        "INSERT INTO runs (name) SELECT '012' FROM _migrations WHERE filename = '011_slow.sql';",
    )

    first = asyncio.create_task(db_module.run_migrations())
    pid = await _until(lambda: _pid_running(holder, "pg_sleep"))
    second = asyncio.create_task(db_module.run_migrations())
    printed = []

    def second_is_waiting():
        printed.append(capsys.readouterr().out)
        return WAITING in "".join(printed)

    await _until(second_is_waiting, timeout=3, what="the second start waiting for the first")
    holder.execute("SELECT pg_terminate_backend(%s)", (pid,))

    with pytest.raises(psycopg.OperationalError):
        await first
    await second

    assert _ran(holder) == ["011", "012"]
    assert _recorded(holder) == ["010_table.sql", "011_slow.sql", "012_after.sql"]


async def test_a_start_stopped_between_two_files_leaves_no_lock(
    migration, pool, holder, capsys, monkeypatch
):
    migration("010_table.sql", RUNS_TABLE)
    await db_module.run_migrations()
    migration("011_one.sql", _run_of("011"))

    held = asyncio.Event()
    commit = psycopg.AsyncConnection.commit

    async def commit_then_hold(self):
        await commit(self)
        if "011_one.sql" in _recorded(holder) and not held.is_set():
            held.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(psycopg.AsyncConnection, "commit", commit_then_hold)
    first = asyncio.create_task(db_module.run_migrations())
    await asyncio.wait_for(held.wait(), timeout=10)

    assert _advisory_locks(holder) == 0

    first.cancel()
    with suppress(asyncio.CancelledError):
        await first
    migration("012_two.sql", _run_of("012"))
    capsys.readouterr()

    await db_module.run_migrations()

    assert WAITING not in capsys.readouterr().out
    assert _ran(holder) == ["011", "012"]


async def test_the_same_start_again_needs_no_lock(migration, pool, holder, capsys):
    migration("001_one.sql", "CREATE TABLE one (x int);")
    await db_module.run_migrations()
    before = holder.execute("SELECT filename, applied_at FROM _migrations").fetchall()
    holder.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
    capsys.readouterr()

    await asyncio.wait_for(db_module.run_migrations(), timeout=3)

    assert WAITING not in capsys.readouterr().out
    assert holder.execute("SELECT filename, applied_at FROM _migrations").fetchall() == before


# ---------------------------------------------------------------------------
# Waiting for the lock
# ---------------------------------------------------------------------------


def _give_up_error(info) -> str:
    return type(info.value).__name__


async def test_a_start_that_cannot_get_the_lock_says_who_has_it_and_gives_up(
    migration, pool, holder, capsys, monkeypatch, conninfo
):
    monkeypatch.setattr(db_module, "MIGRATION_WAIT_SECONDS", 3, raising=False)
    migration("001_one.sql", "CREATE TABLE one (x int);")
    holder_pid = holder.execute("SELECT pg_backend_pid()").fetchone()[0]
    holder.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))

    started = time.monotonic()
    waiting = asyncio.create_task(db_module.run_migrations())
    oldest = 0.0
    while not waiting.done():
        age = holder.execute(
            """SELECT coalesce(max(extract(epoch FROM clock_timestamp() - xact_start)), 0)
               FROM pg_stat_activity
               WHERE datname = current_database() AND pid <> pg_backend_pid()"""
        ).fetchone()[0]
        oldest = max(oldest, float(age))
        await asyncio.sleep(0.05)
    took = time.monotonic() - started

    with pytest.raises(Exception) as info:
        await waiting
    assert _give_up_error(info) == "MigrationLockTimeout"
    assert info.value.pid == holder_pid
    assert 3 <= took < 5
    assert oldest < 1.0, "a transaction stayed open while waiting"
    assert (
        f"Another migration is running (database process {holder_pid}). "
        "Waiting up to 3 seconds for it."
    ) in capsys.readouterr().out
    assert not _exists(holder, "_migrations")
    assert not _exists(holder, "one")


async def test_the_waiting_line_is_repeated(migration, pool, holder, capsys, monkeypatch):
    monkeypatch.setattr(db_module, "MIGRATION_WAIT_SECONDS", 2, raising=False)
    monkeypatch.setattr(db_module, "MIGRATION_NOTICE_SECONDS", 0.6, raising=False)
    migration("001_one.sql", "CREATE TABLE one (x int);")
    holder.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))

    with pytest.raises(Exception) as info:
        await db_module.run_migrations()

    assert _give_up_error(info) == "MigrationLockTimeout"
    # At 0, 0.6, 1.2 and 1.8 seconds.
    assert capsys.readouterr().out.count(WAITING) == 4


async def test_the_wait_starts_again_with_every_file_another_start_records(
    migration, pool, holder, monkeypatch
):
    monkeypatch.setattr(db_module, "MIGRATION_WAIT_SECONDS", 3, raising=False)
    names = ["001_a.sql", "002_b.sql", "003_c.sql"]
    for name in names:
        migration(name, "SELECT 1;")
    holder.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))

    started = time.monotonic()
    waiting = asyncio.create_task(db_module.run_migrations())
    for name in names:
        await asyncio.sleep(2)
        _record_as_another_start(holder, name)
    assert not waiting.done(), "the start did not wait for the lock"
    holder.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
    await asyncio.wait_for(waiting, timeout=10)

    assert time.monotonic() - started >= 6
    assert _recorded(holder) == names


async def test_made_up_names_do_not_make_the_wait_longer(migration, pool, holder, monkeypatch):
    monkeypatch.setattr(db_module, "MIGRATION_WAIT_SECONDS", 2, raising=False)
    migration("001_a.sql", "SELECT 1;")
    holder.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))

    started = time.monotonic()
    waiting = asyncio.create_task(db_module.run_migrations())
    number = 0
    while not waiting.done() and time.monotonic() - started < 8:
        number += 1
        _record_as_another_start(holder, f"made_up_{number}.sql")
        await asyncio.sleep(0.4)

    assert waiting.done(), "the made-up names kept the start waiting"
    with pytest.raises(Exception) as info:
        await waiting
    assert _give_up_error(info) == "MigrationLockTimeout"
    assert time.monotonic() - started < 4


async def test_no_statement_of_the_migration_path_is_prepared(migration, conninfo, monkeypatch):
    """A prepared statement can fail behind a pooler.

    psycopg prepares a statement after five uses, and each file runs the same
    statements again, so this needs more than five files.
    """
    monkeypatch.setattr(db_module, "_pool", None)
    one = await db_module.init_pool(min_size=1, max_size=1, conninfo=conninfo)
    try:
        for number in range(1, 9):
            migration(f"{number:03d}_a.sql", "SELECT 1;")
        await db_module.run_migrations()

        async with one.connection() as conn:
            cur = await conn.execute("SELECT statement FROM pg_prepared_statements", prepare=False)
            assert await cur.fetchall() == []
    finally:
        await one.close()


def test_migrate_ends_with_one_error_line_when_it_gives_up(conninfo, holder, scratch_database):
    holder_pid = holder.execute("SELECT pg_backend_pid()").fetchone()[0]
    holder.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
    wrapper = (
        "import sys\n"
        "import memory_vault.models.db as db\n"
        "db.MIGRATION_WAIT_SECONDS = 2\n"
        "from memory_vault.cli import main\n"
        "sys.argv = ['memory-vault', 'migrate']\n"
        "main()\n"
    )

    done = subprocess.run(
        [sys.executable, "-c", wrapper],
        env={**os.environ, "DB_NAME": scratch_database},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 1
    assert f"database process {holder_pid}" in done.stdout
    last = done.stderr.strip().splitlines()[-1]
    assert last.startswith("ERROR: ")
    assert f"database process {holder_pid}" in last
    assert "Traceback" not in done.stderr


# ---------------------------------------------------------------------------
# The transaction of one file
# ---------------------------------------------------------------------------


async def test_a_failing_file_stores_nothing_and_can_be_run_again(migration, pool, holder):
    migration("001_ok.sql", RUNS_TABLE)
    migration("002_bad.sql", f"CREATE TABLE half (x int); {_run_of('002')} SELECT no_such_thing;")
    migration("003_later.sql", _run_of("003"))

    with pytest.raises(psycopg.errors.UndefinedColumn):
        await db_module.run_migrations()

    assert _recorded(holder) == ["001_ok.sql"]
    assert not _exists(holder, "half")
    assert _ran(holder) == []
    assert _advisory_locks(holder) == 0

    migration("002_bad.sql", f"CREATE TABLE half (x int); {_run_of('002')}")
    await db_module.run_migrations()

    assert _recorded(holder) == ["001_ok.sql", "002_bad.sql", "003_later.sql"]
    assert _ran(holder) == ["002", "003"]


async def test_a_file_runs_read_committed_whatever_the_server_default_is(
    migration, scratch_database, conninfo, holder, monkeypatch
):
    _admin(
        f"ALTER DATABASE \"{scratch_database}\" SET default_transaction_isolation = 'serializable'"
    )
    monkeypatch.setattr(db_module, "_pool", None)
    opened = await db_module.init_pool(min_size=1, max_size=2, conninfo=conninfo)
    try:
        migration(
            "001_level.sql",
            "CREATE TABLE level AS SELECT current_setting('transaction_isolation') AS name;",
        )
        await db_module.run_migrations()
    finally:
        await opened.close()

    assert holder.execute("SELECT name FROM level").fetchone()[0] == "read committed"


@pytest.mark.parametrize("ending", ["COMMIT", "ROLLBACK", "END", "ABORT"])
async def test_a_file_that_ends_the_transaction_stops_the_start(migration, pool, holder, ending):
    migration("001_ends.sql", f"CREATE TABLE one (x int); {ending};")
    migration("002_later.sql", "CREATE TABLE later (x int);")

    with pytest.raises(RuntimeError, match="001_ends.sql"):
        await db_module.run_migrations()

    assert _recorded(holder) == []
    assert not _exists(holder, "later")


def test_the_lock_key_is_fixed_and_not_the_schedulers():
    assert getattr(db_module, "MIGRATION_LOCK_KEY", None) == LOCK_KEY
    assert LOCK_KEY != SCHEDULER_LOCK_KEY


# ---------------------------------------------------------------------------
# The rule for migration files
# ---------------------------------------------------------------------------

_COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_TEXTS = re.compile(r"'(?:[^']|'')*'")
_BODIES = re.compile(r"\$([A-Za-z_]*)\$.*?\$\1\$", re.DOTALL)

# Looked for at the start of a statement.
_BANNED_STATEMENTS = {
    "BEGIN": r"BEGIN\b",
    "COMMIT": r"COMMIT\b",
    "ROLLBACK": r"ROLLBACK\b",
    "END": r"END\b",
    "ABORT": r"ABORT\b",
    "START TRANSACTION": r"START\s+TRANSACTION\b",
    "PREPARE TRANSACTION": r"PREPARE\s+TRANSACTION\b",
    "VACUUM": r"VACUUM\b",
    "SET without LOCAL": r"SET\b(?!\s+LOCAL\b)",
}
# Looked for anywhere, also inside a function or DO body.
_BANNED_ANYWHERE = {
    "CREATE INDEX CONCURRENTLY": r"\bINDEX\s+CONCURRENTLY\b",
    "a session advisory lock": r"\bpg_(?:try_)?advisory_lock(?:_shared)?\s*\(",
}


def _broken_rules(sql: str) -> set[str]:
    code = _COMMENTS.sub(" ", sql)
    broken = {
        rule
        for rule, pattern in _BANNED_ANYWHERE.items()
        if re.search(pattern, code, re.IGNORECASE)
    }
    outside_bodies = _TEXTS.sub("''", _BODIES.sub("''", code))
    for statement in outside_bodies.split(";"):
        broken |= {
            rule
            for rule, pattern in _BANNED_STATEMENTS.items()
            if re.match(pattern, statement.strip(), re.IGNORECASE)
        }
    return broken


def test_every_migration_file_keeps_the_rule():
    folder = Path(db_module.__file__).resolve().parent.parent / "migrations"
    files = sorted(folder.glob("*.sql"))
    assert len(files) >= 10

    broken = {f.name: _broken_rules(f.read_text()) for f in files}

    assert {name: rules for name, rules in broken.items() if rules} == {}


@pytest.mark.parametrize(
    "sql,rule",
    [
        ("BEGIN;", "BEGIN"),
        ("CREATE TABLE a (x int);\ncommit;", "COMMIT"),
        ("ROLLBACK;", "ROLLBACK"),
        ("-- done\nEND;", "END"),
        ("ABORT;", "ABORT"),
        ("START TRANSACTION;", "START TRANSACTION"),
        ("PREPARE TRANSACTION 'a';", "PREPARE TRANSACTION"),
        ("VACUUM chunks;", "VACUUM"),
        ("SET statement_timeout = 0;", "SET without LOCAL"),
        ("CREATE INDEX CONCURRENTLY a ON chunks (id);", "CREATE INDEX CONCURRENTLY"),
        ("SELECT pg_advisory_lock(1);", "a session advisory lock"),
        ("DO $$ BEGIN PERFORM pg_try_advisory_lock(1); END $$;", "a session advisory lock"),
    ],
)
def test_the_check_of_the_rule_finds_a_file_that_breaks_it(sql, rule):
    assert rule in _broken_rules(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SET LOCAL statement_timeout = 0;",
        "UPDATE chunks SET forgotten = false;",
        "SELECT pg_advisory_xact_lock(1);",
        "CREATE FUNCTION f() RETURNS void AS $f$ BEGIN RETURN; END; $f$ LANGUAGE plpgsql;",
        "COMMENT ON TABLE chunks IS 'one; COMMIT; two';",
    ],
)
def test_the_check_of_the_rule_leaves_a_good_file_alone(sql):
    assert _broken_rules(sql) == set()


def test_the_rule_is_written_where_the_next_migration_author_looks():
    doc = db_module.run_migrations.__doc__ or ""
    for words in (
        "BEGIN",
        "COMMIT",
        "ROLLBACK",
        "END",
        "ABORT",
        "START TRANSACTION",
        "PREPARE TRANSACTION",
        "CONCURRENTLY",
        "VACUUM",
        "advisory lock",
        "SET LOCAL",
    ):
        assert words in doc

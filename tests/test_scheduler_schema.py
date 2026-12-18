"""
Migration 010: the `schedules` table and who may touch it.

Migration 009's default privileges only cover tables created by the role that
ran 009, so 010 grants explicitly. The tests assert both what the app role can
do and what the readonly role cannot, following test_least_privilege_roles.py.
"""

from __future__ import annotations

from pathlib import Path

import psycopg
import pytest

from memory_vault.models.db import fetch_all, fetch_one, get_pool
from tests.test_least_privilege_roles import (
    _conninfo_as,
    _drop_login_role,
    _make_login_role,
    _run_role_ddl,
)

MIGRATION = Path(__file__).resolve().parent.parent / "src/memory_vault/migrations/010_schedules.sql"

EXPECTED_COLUMNS = {
    "id",
    "name",
    "operation",
    "arguments",
    "cron_expression",
    "enabled",
    "next_run_at",
    "last_run_at",
    "last_status",
    "last_result",
    "last_error",
    "created_at",
}


async def test_table_has_exactly_the_documented_columns():
    rows = await fetch_all(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'schedules'"
    )
    assert {r["column_name"] for r in rows} == EXPECTED_COLUMNS


async def test_name_is_unique():
    await _run_role_ddl("DELETE FROM schedules")
    insert = (
        "INSERT INTO schedules (name, operation, cron_expression, next_run_at) "
        "VALUES ('dup', 'warm-index', '* * * * *', now())"
    )
    await _run_role_ddl(insert)
    with pytest.raises(psycopg.errors.UniqueViolation):
        await _run_role_ddl(insert)
    await _run_role_ddl("DELETE FROM schedules")


async def test_new_rows_start_enabled_with_no_arguments():
    await _run_role_ddl("DELETE FROM schedules")
    await _run_role_ddl(
        "INSERT INTO schedules (name, operation, cron_expression, next_run_at) "
        "VALUES ('defaults', 'warm-index', '* * * * *', now())"
    )
    row = await fetch_one("SELECT enabled, arguments, last_status FROM schedules")
    assert row["enabled"] is True
    assert row["arguments"] == {}
    assert row["last_status"] is None
    await _run_role_ddl("DELETE FROM schedules")


async def test_rerunning_the_migration_is_safe_and_restores_the_grants():
    """
    The grants are unconditional: they come back even if someone revoked them,
    and the migration does not depend on default privileges being in place.
    """
    await _run_role_ddl("REVOKE ALL ON schedules FROM memory_vault_app, memory_vault_readonly")

    pool = await get_pool()
    async with pool.connection() as conn:
        await conn.execute(MIGRATION.read_text())
        await conn.commit()

    row = await fetch_one(
        """SELECT has_table_privilege('memory_vault_app', 'schedules', 'SELECT') AS s,
                  has_table_privilege('memory_vault_app', 'schedules', 'INSERT') AS i,
                  has_table_privilege('memory_vault_app', 'schedules', 'UPDATE') AS u,
                  has_table_privilege('memory_vault_app', 'schedules', 'DELETE') AS d,
                  has_table_privilege('memory_vault_readonly', 'schedules', 'SELECT') AS rs,
                  has_table_privilege('memory_vault_readonly', 'schedules', 'INSERT') AS ri,
                  has_table_privilege('memory_vault_readonly', 'schedules', 'UPDATE') AS ru,
                  has_table_privilege('memory_vault_readonly', 'schedules', 'DELETE') AS rd"""
    )
    assert [row[k] for k in ("s", "i", "u", "d")] == [True] * 4
    assert [row[k] for k in ("rs", "ri", "ru", "rd")] == [True, False, False, False]


class TestAppRole:
    ROLE = "mv_probe_sched_app"

    @pytest.fixture(autouse=True)
    async def _role(self):
        await _make_login_role(self.ROLE, "memory_vault_app")
        yield
        await _run_role_ddl("DELETE FROM schedules")
        await _drop_login_role(self.ROLE)

    async def test_app_role_can_select_insert_update_and_delete(self):
        async with await psycopg.AsyncConnection.connect(_conninfo_as(self.ROLE)) as conn:
            await conn.execute(
                "INSERT INTO schedules (name, operation, cron_expression, next_run_at) "
                "VALUES ('probe', 'warm-index', '* * * * *', now())"
            )
            cur = await conn.execute("SELECT name FROM schedules WHERE name = 'probe'")
            assert await cur.fetchone() is not None
            await conn.execute("UPDATE schedules SET enabled = false WHERE name = 'probe'")
            await conn.execute("DELETE FROM schedules WHERE name = 'probe'")
            await conn.commit()


class TestReadonlyRole:
    ROLE = "mv_probe_sched_ro"

    @pytest.fixture(autouse=True)
    async def _role(self):
        await _make_login_role(self.ROLE, "memory_vault_readonly")
        await _run_role_ddl(
            "INSERT INTO schedules (name, operation, cron_expression, next_run_at) "
            "VALUES ('ro-row', 'warm-index', '* * * * *', now())"
        )
        yield
        await _run_role_ddl("DELETE FROM schedules")
        await _drop_login_role(self.ROLE)

    async def test_can_select(self):
        async with await psycopg.AsyncConnection.connect(_conninfo_as(self.ROLE)) as conn:
            cur = await conn.execute("SELECT name FROM schedules")
            assert await cur.fetchone() is not None

    @pytest.mark.parametrize(
        "statement",
        [
            "INSERT INTO schedules (name, operation, cron_expression, next_run_at) "
            "VALUES ('x', 'warm-index', '* * * * *', now())",
            "UPDATE schedules SET enabled = false",
            "DELETE FROM schedules",
        ],
    )
    async def test_cannot_write(self, statement):
        async with await psycopg.AsyncConnection.connect(_conninfo_as(self.ROLE)) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await conn.execute(statement)

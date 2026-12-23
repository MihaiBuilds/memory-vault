"""
What the database helpers write to the log when a statement fails.

Postgres error text can quote the values that were in the statement (a unique
violation names the duplicate key). So at the default level the helpers log the
SQL template and the exception's class only, and attach the traceback, which
carries the raw message, only when DEBUG logging is on.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from memory_vault.mcp import server as mcp
from memory_vault.models.db import execute_query, execute_returning
from memory_vault.scheduler import loop

SAMPLE = "sample-value-do-not-log"


@pytest.fixture(autouse=True)
async def _clean_sample_space():
    await execute_query("DELETE FROM memory_spaces WHERE name = %s", (SAMPLE,), commit=True)
    yield
    await execute_query("DELETE FROM memory_spaces WHERE name = %s", (SAMPLE,), commit=True)


async def _make_duplicate_space() -> None:
    await execute_query(
        "INSERT INTO memory_spaces (name, description) VALUES (%s, '')", (SAMPLE,), commit=True
    )


def _records(caplog):
    return [r for r in caplog.records if r.name == "memory_vault.models.db"]


class TestAtTheDefaultLevel:
    async def test_execute_query_logs_no_traceback_and_no_value(self, caplog):
        await _make_duplicate_space()

        with caplog.at_level(logging.INFO), pytest.raises(psycopg.errors.UniqueViolation):
            await _make_duplicate_space()

        records = _records(caplog)
        assert records, "the failure should still be logged"
        for record in records:
            assert record.exc_info is None, "the traceback carries the raw message"
            assert SAMPLE not in record.getMessage()
        assert SAMPLE not in caplog.text
        assert "UniqueViolation" in records[0].getMessage()
        assert "INSERT INTO memory_spaces" in records[0].getMessage()

    async def test_execute_returning_logs_no_traceback_and_no_value(self, caplog):
        await _make_duplicate_space()

        with caplog.at_level(logging.INFO), pytest.raises(psycopg.errors.UniqueViolation):
            await execute_returning(
                "INSERT INTO memory_spaces (name, description) VALUES (%s, '') RETURNING id",
                (SAMPLE,),
            )

        records = _records(caplog)
        assert records
        for record in records:
            assert record.exc_info is None
        assert SAMPLE not in caplog.text
        assert "UniqueViolation" in records[0].getMessage()

    async def test_the_statement_is_still_rolled_back_and_the_error_re_raised(self):
        await _make_duplicate_space()

        with pytest.raises(psycopg.errors.UniqueViolation):
            await _make_duplicate_space()

        # The connection went back to the pool in a usable state.
        await execute_query("SELECT 1")


class TestAtDebug:
    async def test_the_traceback_is_there(self, caplog):
        await _make_duplicate_space()

        with caplog.at_level(logging.DEBUG, logger="memory_vault.models.db"):
            with pytest.raises(psycopg.errors.UniqueViolation):
                await _make_duplicate_space()

        failure = [r for r in _records(caplog) if "failed" in r.getMessage()]
        assert failure
        assert failure[0].exc_info is not None


class TestScheduledPurge:
    async def test_a_scheduled_purge_whose_sql_fails_logs_no_traceback(self, caplog):
        """The path #294 is about: the scheduler's own purge, failing inside the helper."""
        out = json.loads(await mcp.remember(text="A memory forgotten long ago, for the purge."))
        chunk_id = out["chunk_id"]
        await mcp.forget(chunk_id=chunk_id)
        await execute_query(
            """UPDATE chunks SET metadata = jsonb_set(metadata, '{forgotten_at}',
                   to_jsonb((now() - interval '60 days')::text)) WHERE id = %s""",
            (chunk_id,),
        )
        await execute_query(
            f"""CREATE OR REPLACE FUNCTION mv_test_refuse_delete() RETURNS trigger AS $$
                BEGIN RAISE EXCEPTION 'refused {SAMPLE}'; END $$ LANGUAGE plpgsql"""
        )
        await execute_query(
            """CREATE TRIGGER mv_test_refuse BEFORE DELETE ON chunks
               FOR EACH ROW EXECUTE FUNCTION mv_test_refuse_delete()"""
        )
        await execute_query("DELETE FROM schedules")
        await execute_query(
            """INSERT INTO schedules (name, operation, arguments, cron_expression, next_run_at)
               VALUES ('purge-test', 'purge-forgotten', '{"older_than_days": 30}'::jsonb,
                       '* * * * *', %s)""",
            (datetime.now(UTC) - timedelta(minutes=5),),
        )
        try:
            with caplog.at_level(logging.INFO):
                await loop.tick(datetime.now(UTC))
        finally:
            await execute_query("DROP TRIGGER mv_test_refuse ON chunks")
            await execute_query("DROP FUNCTION mv_test_refuse_delete()")
            await execute_query("DELETE FROM schedules")

        assert caplog.records
        assert any("failed" in r.getMessage() for r in caplog.records)
        for record in caplog.records:
            assert record.exc_info is None, record.getMessage()
        # The scheduler's own lines carry its redacted error text by design. The
        # purge runs one transaction of its own rather than the helper's
        # single statements, and neither it nor the helper may log the text.
        quiet = [
            r
            for r in caplog.records
            if r.name in ("memory_vault.models.db", "memory_vault.services.maintenance")
        ]
        assert all(SAMPLE not in r.getMessage() for r in quiet)

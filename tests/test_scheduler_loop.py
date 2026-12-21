"""
The scheduler's tick: what fires, what is recorded, and what never fires.

Ticks are driven one at a time with a fixed clock; nothing sleeps. Operations
are replaced in the fixed mapping by recorders where the test is about the
loop, and run for real where the test is about deletion.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest

from memory_vault.models.db import execute_query, fetch_all, fetch_one
from memory_vault.scheduler import loop, operations
from memory_vault.scheduler.operations import Operation

NOW = datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)
PAST = NOW - timedelta(minutes=5)
FUTURE = NOW + timedelta(minutes=5)


@pytest.fixture(autouse=True)
async def _clean_schedules():
    await execute_query("DELETE FROM schedules")
    yield
    await execute_query("DELETE FROM schedules")


async def _insert(
    name="s1",
    *,
    operation="warm-index",
    arguments="{}",
    cron="* * * * *",
    enabled=True,
    next_run_at=PAST,
):
    await execute_query(
        """INSERT INTO schedules (name, operation, arguments, cron_expression, enabled, next_run_at)
           VALUES (%s, %s, %s::jsonb, %s, %s, %s)""",
        (name, operation, arguments, cron, enabled, next_run_at),
    )


async def _row(name="s1"):
    return await fetch_one("SELECT * FROM schedules WHERE name = %s", (name,))


class Recorder:
    """Replaces an operation in the mapping and records each call."""

    def __init__(self, result=None, error=None):
        self.calls: list[dict] = []
        self._result = {"success": True} if result is None else result
        self._error = error
        self.seen_next_run_at = None

    async def run(self, arguments):
        self.calls.append(arguments)
        self.seen_next_run_at = (await _row())["next_run_at"]
        if self._error:
            raise self._error
        return self._result


@pytest.fixture
def recorder(monkeypatch):
    def _install(name="warm-index", **kwargs):
        rec = Recorder(**kwargs)
        original = operations.OPERATIONS[name]
        monkeypatch.setitem(
            operations.OPERATIONS, name, Operation(check=original.check, run=rec.run)
        )
        return rec

    return _install


class TestDueSchedules:
    async def test_a_due_schedule_fires_once_and_moves_to_the_next_fire(self, recorder):
        rec = recorder()
        await _insert(next_run_at=PAST)

        await loop.tick(NOW)

        row = await _row()
        assert len(rec.calls) == 1
        # Skip-not-catch-up: anchored on now, not on the slot that was missed.
        assert row["next_run_at"] == datetime(2026, 1, 1, 12, 1, 0, tzinfo=UTC)
        assert row["last_status"] == "ok"
        assert row["last_run_at"] == NOW

    async def test_next_run_is_saved_before_the_operation_runs(self, recorder):
        rec = recorder()
        await _insert(next_run_at=PAST)

        await loop.tick(NOW)

        assert rec.seen_next_run_at == datetime(2026, 1, 1, 12, 1, 0, tzinfo=UTC)

    async def test_the_same_slot_does_not_fire_twice(self, recorder):
        rec = recorder()
        await _insert(next_run_at=PAST)

        await loop.tick(NOW)
        await loop.tick(NOW + timedelta(seconds=10))

        assert len(rec.calls) == 1

    async def test_a_schedule_that_is_not_due_does_not_fire(self, recorder):
        rec = recorder()
        await _insert(next_run_at=FUTURE)

        await loop.tick(NOW)

        assert rec.calls == []
        assert (await _row())["last_status"] is None

    async def test_a_disabled_schedule_does_not_fire(self, recorder):
        rec = recorder()
        await _insert(enabled=False, next_run_at=PAST)

        await loop.tick(NOW)

        assert rec.calls == []

    async def test_a_tick_with_an_empty_table_changes_nothing(self):
        await loop.tick(NOW)

        assert await fetch_all("SELECT * FROM schedules") == []


class TestBrokenSchedulesFireNothing:
    @pytest.mark.parametrize("cron", ["not a cron", "* * * * * *", "0 0 30 2 *", ""])
    async def test_a_bad_cron_is_disabled_and_never_fires(self, recorder, cron, caplog):
        rec = recorder()
        await _insert(cron=cron, next_run_at=PAST)

        with caplog.at_level(logging.WARNING):
            await loop.tick(NOW)
            await loop.tick(NOW + timedelta(seconds=10))

        row = await _row()
        assert rec.calls == []
        assert row["enabled"] is False
        assert row["last_status"] == "failed"
        assert row["last_error"]
        failures = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(failures) == 1, "one failure, not one per tick"

    @pytest.mark.parametrize(
        "arguments",
        [
            '{"older_than_days": -1}',
            '{"older_than_days": "30"}',
            '{"older_than_days": true}',
            '{"older_than_days": 99999}',
            '{"older_than_days": 6}',
            '{"older_than_days": 0}',
            '{"older_than_days": 30, "extra": 1}',
            "[]",
            "null",
        ],
    )
    async def test_tampered_arguments_run_nothing_and_fail_once(self, arguments, caplog):
        await _insert(operation="purge-forgotten", arguments=arguments, next_run_at=PAST)
        forgotten = await _forgotten_chunk(days_ago=400)

        with caplog.at_level(logging.WARNING):
            await loop.tick(NOW)
            await loop.tick(NOW + timedelta(seconds=10))

        row = await _row()
        assert await _exists(forgotten), "a tampered row must delete nothing"
        assert row["last_status"] == "failed"
        assert row["enabled"] is False
        assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1

    async def test_an_unknown_operation_runs_nothing_and_fails_once(self, caplog):
        await _insert(operation="shell", arguments='{"command": "id"}', next_run_at=PAST)

        with caplog.at_level(logging.WARNING):
            await loop.tick(NOW)
            await loop.tick(NOW + timedelta(seconds=10))

        row = await _row()
        assert row["last_status"] == "failed"
        assert row["enabled"] is False
        assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1

    async def test_a_broken_row_does_not_stop_the_next_one(self, recorder):
        rec = recorder()
        await _insert("a-broken", cron="nope", next_run_at=PAST - timedelta(minutes=1))
        await _insert("b-good", next_run_at=PAST)

        await loop.tick(NOW)

        assert len(rec.calls) == 1


class TestFailedOperations:
    async def test_success_false_is_recorded_as_failed(self, recorder):
        recorder(result={"success": False, "error": "nope"})
        await _insert()

        await loop.tick(NOW)

        row = await _row()
        assert row["last_status"] == "failed"
        assert "nope" in row["last_error"]
        assert row["enabled"] is True, "a failed run is not a broken row; it tries again next time"

    async def test_an_exception_is_recorded_as_failed(self, recorder):
        recorder(error=RuntimeError("boom"))
        await _insert()

        await loop.tick(NOW)

        row = await _row()
        assert row["last_status"] == "failed"
        assert "boom" in row["last_error"]
        assert row["next_run_at"] > NOW

    async def test_the_next_due_schedule_still_fires_after_a_failure(self, monkeypatch):
        fired = []

        async def _fail(arguments):
            raise RuntimeError("first fails")

        async def _ok(arguments):
            fired.append(arguments)
            return {"success": True}

        monkeypatch.setitem(
            operations.OPERATIONS,
            "warm-index",
            Operation(check=operations.OPERATIONS["warm-index"].check, run=_fail),
        )
        monkeypatch.setitem(
            operations.OPERATIONS,
            "purge-forgotten",
            Operation(check=operations.OPERATIONS["purge-forgotten"].check, run=_ok),
        )
        await _insert("a-first", operation="warm-index", next_run_at=PAST - timedelta(minutes=1))
        await _insert("b-second", operation="purge-forgotten", next_run_at=PAST)

        await loop.tick(NOW)

        assert len(fired) == 1
        assert (await _row("a-first"))["last_status"] == "failed"
        assert (await _row("b-second"))["last_status"] == "ok"


class TestErrorText:
    async def test_last_error_is_cut_to_a_fixed_length(self, recorder):
        recorder(error=RuntimeError("x" * 10_000))
        await _insert()

        await loop.tick(NOW)

        assert len((await _row())["last_error"]) <= loop.MAX_ERROR_LENGTH

    async def test_last_error_holds_no_connection_string(self, recorder):
        recorder(
            error=RuntimeError(
                "connection to postgresql://memory_vault:hunter2@db:5432/memory_vault failed; "
                "host=db password=hunter2 dbname=x"
            )
        )
        await _insert()

        await loop.tick(NOW)

        error = (await _row())["last_error"]
        assert "hunter2" not in error
        assert "postgresql://" not in error


SECRET_FORMS = [
    "dbname=x password='hunter2 two words' host=db",
    'password="hunter2 two words"',
    "PGPASSWORD=hunter2 psql failed",
    "password: hunter2",
    'config {"password": "hunter2"} rejected',
    "token=hunter2",
    "secret=hunter2",
    "api_key=hunter2",
    "api-key: hunter2",
    "Authorization: Bearer hunter2",
    "sent bearer hunter2 to host",
    "postgresql://memory_vault:hunter2@db:5432/memory_vault",
]


class TestRedaction:
    @pytest.mark.parametrize("text", SECRET_FORMS)
    def test_no_secret_survives(self, text):
        shortened = loop.shorten_error(text)

        for word in ("hunter2", "two", "words"):
            assert word not in shortened, shortened

    def test_ordinary_text_is_left_alone(self):
        text = "connection refused: is the server running on host db?"

        assert loop.shorten_error(text) == text


class TestLogsAreRedactedToo:
    """
    The database column was redacted from the start. The log file is the other
    place an error lands, and it sits on a volume the app shares.
    """

    LEAK = "failed for postgresql://memory_vault:hunter2@db/x password=hunter2"

    def _assert_clean(self, caplog):
        assert "hunter2" not in caplog.text
        for record in caplog.records:
            assert "hunter2" not in record.getMessage()
            assert record.exc_info is None, "tracebacks carry the raw message"

    async def test_a_failing_operation_does_not_log_the_secret(self, recorder, caplog):
        recorder(error=RuntimeError(self.LEAK))
        await _insert()

        with caplog.at_level(logging.INFO):
            await loop.tick(NOW)

        self._assert_clean(caplog)
        assert caplog.records, "the failure should still be logged"

    async def test_a_disabled_row_does_not_log_the_secret(self, caplog, monkeypatch):
        await _insert(cron="nope", next_run_at=PAST)

        def _explode(expression):
            raise ValueError(self.LEAK)

        monkeypatch.setattr(loop.CronExpression, "parse", staticmethod(_explode))

        with caplog.at_level(logging.INFO):
            await loop.tick(NOW)

        self._assert_clean(caplog)

    async def test_an_error_in_the_bookkeeping_does_not_log_the_secret(self, caplog, monkeypatch):
        await _insert(next_run_at=PAST)

        async def _explode(schedule, now):
            raise RuntimeError(self.LEAK)

        monkeypatch.setattr(loop, "_fire_one", _explode)

        with caplog.at_level(logging.INFO):
            await loop.tick(NOW)

        self._assert_clean(caplog)
        assert caplog.records

    async def test_a_failed_tick_in_the_run_loop_does_not_log_the_secret(self, caplog, monkeypatch):
        import asyncio

        async def _explode(now):
            raise RuntimeError(self.LEAK)

        monkeypatch.setattr(loop, "tick", _explode)
        stop = asyncio.Event()

        with caplog.at_level(logging.INFO):
            task = asyncio.create_task(
                loop.run_scheduler(poll_interval=0.01, stop=stop, install_signal_handlers=False)
            )
            await asyncio.sleep(0.2)
            stop.set()
            await asyncio.wait_for(task, timeout=5)

        self._assert_clean(caplog)
        assert any("tick" in r.getMessage().lower() for r in caplog.records)


class TestPurgeThroughTheLoop:
    async def test_a_successful_purge_stores_counts_and_logs_one_line(self, caplog):
        old = await _forgotten_chunk(days_ago=60)
        await _insert("nightly", operation="purge-forgotten", arguments='{"older_than_days": 30}')

        with caplog.at_level(logging.INFO):
            await loop.tick(NOW)

        row = await _row("nightly")
        assert not await _exists(old)
        assert row["last_status"] == "ok"
        assert row["last_result"]["purged"] == 1
        assert row["last_result"]["remaining"] == 0
        lines = [r.getMessage() for r in caplog.records if "purge-forgotten" in r.getMessage()]
        assert len(lines) == 1
        for needle in ("nightly", "older_than_days", "30", "purged=1", "remaining=0"):
            assert needle in lines[0]

    async def test_no_argument_uses_the_default_age_of_thirty_days(self):
        one_day = await _forgotten_chunk(days_ago=1)
        forty = await _forgotten_chunk(days_ago=40)
        await _insert("nightly", operation="purge-forgotten", arguments="{}")

        await loop.tick(NOW)

        assert await _exists(one_day), "forgotten yesterday must survive a scheduled purge"
        assert not await _exists(forty)

    async def test_six_days_survives_a_schedule_set_to_seven(self):
        six = await _forgotten_chunk(days_ago=6)
        eight = await _forgotten_chunk(days_ago=8)
        await _insert("weekly", operation="purge-forgotten", arguments='{"older_than_days": 7}')

        await loop.tick(NOW)

        assert await _exists(six)
        assert not await _exists(eight)

    async def test_warm_index_runs_for_real(self):
        await _insert("warm", operation="warm-index")

        await loop.tick(NOW)

        row = await _row("warm")
        assert row["last_status"] == "ok"
        assert "elapsed_ms" in row["last_result"]


async def _forgotten_chunk(days_ago: int) -> str:
    row = await fetch_one(
        """INSERT INTO chunks (space_id, content, embedding, metadata)
           VALUES ((SELECT id FROM memory_spaces ORDER BY name LIMIT 1), 'x', %s::vector,
                   jsonb_build_object('forgotten', true,
                       'forgotten_at', (now() - make_interval(days => %s))::text))
           RETURNING id""",
        ("[" + ",".join(["0"] * 384) + "]", days_ago),
    )
    return str(row["id"])


async def _exists(chunk_id: str) -> bool:
    return await fetch_one("SELECT 1 AS x FROM chunks WHERE id = %s", (chunk_id,)) is not None


# ---------------------------------------------------------------------------
# More forms a secret can take (the follow-ups to the first redaction pass)
# ---------------------------------------------------------------------------

SECRET = "s3cr3t-value"
# 43 characters from the urlsafe alphabet, as the tail of an `mv_` token has:
# one with a "-" in the first 5 and a "_" later, and one with neither.
TOKEN_WITH_DASH = "mv_" + "ab-Cd" + "Xy_Zq" + "0123456789" * 3 + "abc"
TOKEN_PLAIN = "mv_" + "AbCdEfGhIj" * 4 + "KlM"

# (what the text holds, the pieces that must not survive)
FORM_CASES = {
    "authorization basic": (f"Authorization: Basic {SECRET}", [SECRET]),
    "authorization token": (f"Authorization: Token {SECRET}", [SECRET]),
    "authorization lower case": (f"authorization: basic {SECRET}", [SECRET]),
    "mv token with - and _": (f"request used {TOKEN_WITH_DASH} twice", [TOKEN_WITH_DASH[3:]]),
    "mv token with neither": (f"request used {TOKEN_PLAIN} twice", [TOKEN_PLAIN[3:]]),
    "SECRET_KEY": (f"SECRET_KEY={SECRET}", [SECRET]),
    "private_key": (f"private_key={SECRET}", [SECRET]),
    "PRIVATE-KEY": (f"PRIVATE-KEY: {SECRET}", [SECRET]),
    "passphrase": (f"passphrase={SECRET}", [SECRET]),
    "credential": (f"credential={SECRET}", [SECRET]),
    "DB_CREDENTIALS": (f"DB_CREDENTIALS={SECRET}", [SECRET]),
    "unclosed single quote": (f"password='{SECRET} more words", [SECRET, "more", "words"]),
    "unclosed double quote": (f'password="{SECRET} more words', [SECRET, "more", "words"]),
    "escaped quotes in json": ('{\\"password\\": \\"' + SECRET + '\\"}', [SECRET]),
    "escaped single quotes": (f"password=\\'{SECRET}\\'", [SECRET]),
}


class TestRedactionForms:
    @pytest.mark.parametrize("name", FORM_CASES)
    def test_the_secret_is_hidden(self, name):
        text, pieces = FORM_CASES[name]

        shortened = loop.shorten_error(text)

        for piece in pieces:
            assert piece not in shortened, shortened
        # Not even in part: no 8-character run of the secret's own text survives.
        for piece in pieces:
            for i in range(0, len(piece) - 8):
                assert piece[i : i + 8] not in shortened, shortened

    def test_the_cap_still_holds_after_redaction(self):
        text = f"password={SECRET} " + "x" * 1000

        assert len(loop.shorten_error(text)) == loop.MAX_ERROR_LENGTH

    @pytest.mark.parametrize(
        "text",
        [
            'relation "schedules" does not exist',
            "connection refused",
            "older_than_days must be an integer",
            "tokenizer failed",
            "the secretary was not in",
        ],
    )
    def test_ordinary_text_is_not_over_redacted(self, text):
        assert loop.shorten_error(text) == text


class TestEveryFormStaysOutOfTheLog:
    @pytest.mark.parametrize("name", FORM_CASES)
    async def test_a_failing_operation_logs_no_secret(self, name, recorder, caplog):
        text, pieces = FORM_CASES[name]
        recorder(error=RuntimeError(text))
        await _insert()

        with caplog.at_level(logging.INFO):
            await loop.tick(NOW)

        assert caplog.records, "the failure should still be logged"
        for record in caplog.records:
            shown = record.getMessage() + " " + " ".join(str(a) for a in record.args or ())
            for piece in pieces:
                assert piece not in shown, shown
        for piece in pieces:
            assert piece not in caplog.text
        row = await _row()
        for piece in pieces:
            assert piece not in (row["last_error"] or "")


class TestOneLogFormatForScheduleNames:
    """A name edited in the database can hold a newline; the log must not break a line."""

    NAME = "evil\nname"

    @pytest.fixture
    def operation(self, monkeypatch):
        def _install(*, error=None):
            async def run(arguments):
                if error:
                    raise error
                return {"success": True}

            original = operations.OPERATIONS["warm-index"]
            monkeypatch.setitem(
                operations.OPERATIONS, "warm-index", Operation(check=original.check, run=run)
            )

        return _install

    async def test_a_successful_run_logs_the_name_escaped(self, operation, caplog):
        operation()
        await _insert(self.NAME)

        with caplog.at_level(logging.INFO):
            await loop.tick(NOW)

        lines = [r.getMessage() for r in caplog.records if "Scheduled run:" in r.getMessage()]
        assert len(lines) == 1
        assert "\n" not in lines[0]
        assert repr(self.NAME) in lines[0]

    async def test_a_failed_run_logs_the_name_escaped(self, operation, caplog):
        operation(error=RuntimeError("boom"))
        await _insert(self.NAME)

        with caplog.at_level(logging.INFO):
            await loop.tick(NOW)

        assert len(caplog.records) >= 2
        for record in caplog.records:
            assert "\n" not in record.getMessage()
        failed = [
            r.getMessage() for r in caplog.records if "Scheduled run failed" in r.getMessage()
        ]
        assert len(failed) == 1
        assert repr(self.NAME) in failed[0]

    def test_no_other_format_is_left_in_the_source(self):
        import inspect

        source = inspect.getsource(loop)
        assert "schedule=%s" not in source
        assert "Schedule %s" not in source

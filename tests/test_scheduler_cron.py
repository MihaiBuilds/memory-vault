"""
Cron parsing for the opt-in scheduler.

The parser is a thin wrapper over croniter, narrowed to standard 5-field cron
in UTC: minute granularity, no surprise sub-minute fires, and no croniter
extensions (L, #, H) whose meaning would need explaining.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from memory_vault.scheduler.cron import CronExpression, InvalidCronError


class TestParse:
    def test_accepts_exactly_five_fields(self):
        assert str(CronExpression.parse("*/5 * * * *")) == "*/5 * * * *"

    def test_surrounding_whitespace_is_stripped(self):
        assert str(CronExpression.parse("  0 3 * * *  ")) == "0 3 * * *"

    @pytest.mark.parametrize(
        "expression",
        [
            "* * * * * *",  # six fields: croniter would read the sixth as seconds
            "0 0 1 1 * 2030",  # seven fields
            "* * * *",  # four
            "",
            "   ",
            "@daily",
        ],
    )
    def test_rejects_other_field_counts_and_empty(self, expression):
        with pytest.raises(InvalidCronError):
            CronExpression.parse(expression)

    @pytest.mark.parametrize("value", [None, 5, ["* * * * *"], b"* * * * *"])
    def test_rejects_non_strings(self, value):
        with pytest.raises(InvalidCronError):
            CronExpression.parse(value)

    @pytest.mark.parametrize("expression", ["61 * * * *", "* 25 * * *", "abc * * * *"])
    def test_rejects_out_of_range_and_garbage(self, expression):
        with pytest.raises(InvalidCronError):
            CronExpression.parse(expression)

    def test_rejects_an_expression_that_never_matches(self):
        """30 February does not exist; accepting it would store a schedule that can never fire."""
        with pytest.raises(InvalidCronError):
            CronExpression.parse("0 0 30 2 *")

    @pytest.mark.parametrize(
        "expression",
        [
            "0 0 L * *",  # last day of month
            "0 0 * * 5#2",  # second Friday
            "0 0 * * 5L",  # last Friday
            "H * * * *",  # hashed value, needs a hash id
            "R * * * *",  # random value: a different fire time at every parse
            "0 R * * *",
            "0 0 * * R",
            "R(0-30) * * * *",
            "0 0 * * r",
        ],
    )
    def test_rejects_croniter_extensions(self, expression):
        with pytest.raises(InvalidCronError):
            CronExpression.parse(expression)

    def test_names_for_months_and_weekdays_are_still_accepted(self):
        """The extension check must not trip on 'thu' or 'jul', which contain h and l."""
        CronExpression.parse("0 0 * jul thu")
        CronExpression.parse("0 0 * mar sat")  # no stray r or h either


class TestNextFire:
    def test_returns_a_utc_time_strictly_after_the_input(self):
        cron = CronExpression.parse("*/5 * * * *")
        moment = datetime(2026, 1, 1, 12, 5, 0, tzinfo=UTC)

        result = cron.next_fire_after(moment)

        assert result == datetime(2026, 1, 1, 12, 10, 0, tzinfo=UTC)
        assert result.utcoffset() == timedelta(0)

    def test_rejects_naive_datetimes(self):
        cron = CronExpression.parse("* * * * *")
        with pytest.raises(InvalidCronError):
            cron.next_fire_after(datetime(2026, 1, 1, 12, 0, 0))

    def test_converts_other_time_zones_to_utc(self):
        cron = CronExpression.parse("0 12 * * *")
        plus_two = timezone(timedelta(hours=2))
        # 13:00 at +02:00 is 11:00 UTC, so the next 12:00 UTC is an hour away.
        moment = datetime(2026, 1, 1, 13, 0, 0, tzinfo=plus_two)

        assert cron.next_fire_after(moment) == datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    def test_day_of_month_and_day_of_week_combine_as_or(self):
        """
        Standard cron semantics, which the README documents: when both day
        fields are restricted, a day matching either one fires.
        """
        cron = CronExpression.parse("0 0 13 * 5")  # the 13th, or any Friday
        # 2026-01-01 is a Thursday, so the next fire is Friday 2 January,
        # not the 13th (which would be the AND reading).
        moment = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

        assert cron.next_fire_after(moment) == datetime(2026, 1, 2, 0, 0, 0, tzinfo=UTC)

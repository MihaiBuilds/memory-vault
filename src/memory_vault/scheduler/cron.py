"""
Cron expression parsing, a thin wrapper around ``croniter``.

Adapted from The Brain's ``src/scheduler/cron.py`` (MIT, MihaiBuilds):
https://github.com/MihaiBuilds/the-brain

The wrapper exists so the rest of the code depends on ``CronExpression`` rather
than on a third-party library directly.

Standard 5-field cron only: ``minute hour day-of-month month day-of-week``.
``croniter`` itself accepts more, and everything it accepts beyond the plain
form is rejected here so a schedule means what it looks like it means:

- 6 and 7 fields (seconds, years): minute granularity only;
- ``@daily`` style nicknames: they are one field, not five;
- ``L``, ``#``, ``H`` and ``R``: croniter extensions with no meaning in standard
  cron. ``H`` is a hashed value and ``R`` a random one, so a schedule using
  either would fire at a different time every time it is read;
- an expression that never matches, such as ``0 0 30 2 *``.

All times are UTC. When both day-of-month and day-of-week are restricted, a day
matching either fires, as in standard cron.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from croniter import croniter


class InvalidCronError(ValueError):
    """Raised when a cron expression cannot be parsed, or is not plain 5-field cron."""


# L, #, H and R are croniter extensions. A bare letter L, H or R is one of them,
# whereas the same letters inside a month or weekday name (jul, thu, mar) are not.
_EXTENSION = re.compile(r"#|(?<![A-Za-z])[LlHhRr](?![A-Za-z])")


class CronExpression:
    """A parsed cron expression that can produce the next fire time after a moment."""

    def __init__(self, expression: str) -> None:
        self._expression = expression

    @classmethod
    def parse(cls, expression: str) -> CronExpression:
        """Parse and validate ``expression``. Raises ``InvalidCronError`` on bad input."""
        if not isinstance(expression, str):
            raise InvalidCronError(
                f"cron expression must be a string, got {type(expression).__name__}"
            )

        stripped = expression.strip()
        if not stripped:
            raise InvalidCronError("cron expression must not be empty")

        if len(stripped.split()) != 5:
            raise InvalidCronError(
                f"cron expression must have exactly 5 fields "
                f"(minute hour day-of-month month day-of-week); got: {expression!r}"
            )

        if _EXTENSION.search(stripped):
            raise InvalidCronError(
                f"L, #, H and R are not supported in cron expressions; got: {expression!r}"
            )

        parsed = cls(stripped)
        try:
            # croniter validates the fields lazily in some versions, and raises
            # when no date can ever match. Asking for one fire time covers both.
            parsed.next_fire_after(datetime.now(UTC))
        except InvalidCronError:
            raise
        except Exception as exc:
            raise InvalidCronError(f"invalid cron expression {expression!r}: {exc}") from exc

        return parsed

    def next_fire_after(self, moment: datetime) -> datetime:
        """Return the first fire time strictly after ``moment`` (UTC).

        ``moment`` must be timezone-aware. The returned datetime is in UTC.
        """
        if moment.tzinfo is None:
            raise InvalidCronError("next_fire_after requires a timezone-aware datetime")

        moment_utc = moment.astimezone(UTC)
        iterator = croniter(self._expression, moment_utc)
        return iterator.get_next(datetime).astimezone(UTC)

    def __str__(self) -> str:
        return self._expression

    def __repr__(self) -> str:
        return f"CronExpression({self._expression!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CronExpression):
            return NotImplemented
        return self._expression == other._expression

    def __hash__(self) -> int:
        return hash(self._expression)

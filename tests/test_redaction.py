"""The shared redaction rules must stay fast on hostile text."""

from __future__ import annotations

import time

from memory_vault.diagnose import _redact_line
from memory_vault.redaction import redact_secrets

# Generous: the bounded rules take milliseconds on this text, the unbounded ones
# took over a minute. The limit only has to tell those two apart.
LIMIT_SECONDS = 10.0


def _seconds(fn, text: str) -> float:
    start = time.perf_counter()
    fn(text)
    return time.perf_counter() - start


def test_a_very_long_word_of_key_words_does_not_take_quadratic_time():
    text = "password" * 20_000  # 160,000 characters, no `=` or `:` anywhere
    assert _seconds(redact_secrets, text) < LIMIT_SECONDS


def test_the_diagnose_rule_is_fast_on_the_same_text():
    text = "password" * 20_000
    assert _seconds(_redact_line, text) < LIMIT_SECONDS


def test_a_long_run_of_one_character_after_a_key_word_is_fast():
    text = "token" + "a" * 200_000
    assert _seconds(redact_secrets, text) < LIMIT_SECONDS


def test_a_key_with_a_normal_suffix_is_still_hidden():
    out = redact_secrets("DB_PASSWORD_FILE_PATH=hunter2hunter2")
    assert "hunter2" not in out
    out = redact_secrets("my_credentials_for_the_staging_server=hunter2hunter2")
    assert "hunter2" not in out


def test_a_suffix_of_exactly_64_characters_is_still_hidden():
    at_bound = "password" + "x" * 64 + "=hunter2hunter2"
    assert "hunter2" not in redact_secrets(at_bound)

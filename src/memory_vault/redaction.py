"""
Shared rules for hiding secrets in text that is stored or logged.

Two callers use them: the scheduler (`shorten_error`, for the error text it
stores and logs) and `memory-vault diagnose` (the sweep over a log bundle that
is meant to be posted in a public Issue). They keep one list of key words and
one token pattern here so a fix lands in both.

This is a safety net, not a guarantee. Discipline (never log content or
secrets) is the primary defence.
"""

from __future__ import annotations

import re

# Words that mark a setting as secret. Matched anywhere in a key name, so
# PGPASSWORD and DB_CREDENTIALS are caught as well as password and credential.
# One list: add a word here and both callers see it.
SECRET_KEY_WORDS = (
    "password",
    "passwd",
    "pwd",
    "passphrase",
    "secret",
    "token",
    "api[_-]?key",
    "private[_-]?key",
    "credential",
)

# A key name: one of the words, then a suffix of up to 64 characters
# (`SECRET_KEY`, `DB_CREDENTIALS`). The suffix is bounded on purpose: the engine
# tries every place a word occurs, and an unbounded suffix on a long text such as
# "passwordpassword..." with no `=` or `:` after it re-reads the rest of the text
# from each one, so the time grows with the square of the length.
SECRET_KEY = r"(?:" + "|".join(SECRET_KEY_WORDS) + r")[\w-]{0,64}"

# The scheduler's text rule also takes `authorization` as a key. `diagnose` does
# not: its own bearer rule has already turned the value into `Bearer ***`, and
# the key rule would then eat the word `Bearer`.
_SETTING_KEY = r"(?:" + "|".join((*SECRET_KEY_WORDS, "authorization")) + r")[\w-]{0,64}"

# `mv_` plus 43 characters of `secrets.token_urlsafe(32)`, whose alphabet also
# has `-` and `_`. A pattern limited to letters and digits stops at the first
# `-` or `_` and leaves a tail in clear, or matches nothing at all.
MV_TOKEN = re.compile(r"mv_[A-Za-z0-9_-]{10,}")

_URL = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+")
_BEARER = re.compile(r"(?i)\bbearer\s+\S+")

# `Authorization: Basic <credential>`: without this rule the generic one below
# takes only the scheme word and leaves the credential.
_AUTH_SCHEME = re.compile(
    r"""(?ix)
    (authorization(?:\\?["'])?\s*[:=]\s*)
    ((?:basic|token|bearer|digest|negotiate|apikey|mv)\s+)
    \S+
    """
)

# A key, an optional closing quote (possibly backslash-escaped, as in a JSON
# string shown with repr), `=` or `:`, then the value. The value is, in order:
#   1. an escaped-quote value, up to the matching escaped quote;
#   2. a single- or double-quoted value (it may hold spaces, as libpq does);
#   3. a quote that is never closed: everything to the end of the text;
#   4. a bare word.
_SECRET_SETTING = re.compile(
    r"""(?isx)
    ("""
    + _SETTING_KEY
    + r""")
    ((?:\\?["'])?\s*[:=]\s*)
    (
        \\(["']).*?\\\4
      | '(?:[^'\\]|\\.)*'
      | "(?:[^"\\]|\\.)*"
      | \\?["'].*
      | \S+
    )
    """
)


def redact_secrets(text: str, marker: str = "[redacted]") -> str:
    """Return `text` with URLs, bearer tokens, `mv_` tokens and secret settings hidden.

    Order matters: the scheme rule must run before the generic setting rule, or
    the generic one eats only the scheme word.
    """
    text = _URL.sub(marker, text)
    text = _BEARER.sub(f"Bearer {marker}", text)
    text = _AUTH_SCHEME.sub(lambda m: f"{m.group(1)}{m.group(2)}{marker}", text)
    text = _SECRET_SETTING.sub(lambda m: f"{m.group(1)}{m.group(2)}{marker}", text)
    text = MV_TOKEN.sub(marker, text)
    return text

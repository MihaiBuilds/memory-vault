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

# A key name: one of the words or `authorization`, then a suffix of up to 64
# characters (`SECRET_KEY`, `DB_CREDENTIALS`). The suffix is bounded on purpose:
# the engine tries every place a word occurs, and an unbounded suffix on a long
# text such as "passwordpassword..." with no `=` or `:` after it re-reads the rest
# of the text from each one, so the time grows with the square of the length.
_SETTING_KEY = r"(?:" + "|".join((*SECRET_KEY_WORDS, "authorization")) + r")[\w-]{0,64}"

# `mv_` plus 43 characters of `secrets.token_urlsafe(32)`, whose alphabet also
# has `-` and `_`. A pattern limited to letters and digits stops at the first
# `-` or `_` and leaves a tail in clear, or matches nothing at all.
MV_TOKEN = re.compile(r"mv_[A-Za-z0-9_-]{10,}")

# There is no `\b` in front: an address glued to the text before it is hidden
# too.
_URL = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]{0,63}://\S+")
# No `\b`: in a JSON string the word can follow `\n` directly.
_BEARER = re.compile(r"(?i)bearer\s+\S+")

# A key that is recognised by how it starts, without a name in front: the start,
# 16 or more key characters, and for a JWT the parts after each dot. Not after a
# letter or digit ("task-..." is a word), except the letter of a JSON escape.
_BARE_KEY = re.compile(
    r"(?:(?<![A-Za-z0-9])|(?<=\\[nrtbf]))"
    r"(?:sk-|ghp_|hf_|eyJ)[A-Za-z0-9_-]{16,}(?:\.[A-Za-z0-9_-]+)*"
)

# The scheme words of an authorization header.
_SCHEMES = ("basic", "token", "bearer", "digest", "negotiate", "apikey", "mv")

# `Authorization: Basic <credential>`: without this rule the generic one below
# takes only the scheme word and leaves the credential.
_AUTH_SCHEME = re.compile(
    r"""(?ix)
    (authorization(?:\\*["'])?\s*[:=]\s*)
    ((?:"""
    + "|".join(_SCHEMES)
    + r""")\s+)
    \S+
    """
)

# A key, an optional closing quote (possibly backslash-escaped, as in a JSON
# string shown with repr), `=` or `:`, then the value. The value is, in order:
#   1. an escaped-quote value, up to the quote with the same number of backslashes;
#   2. a single- or double-quoted value (it may hold spaces, as libpq does);
#   3. a quote that is never closed: everything to the end of the text;
#   4. a bare word.
_SECRET_SETTING = re.compile(
    r"""(?isx)
    ("""
    + _SETTING_KEY
    + r""")
    ((?:\\*["'])?\s*[:=]\s*)
    (
        (\\+)(["']).*?(?<!\\)\4\5
      | '(?:[^'\\]|\\.)*'
      | "(?:[^"\\]|\\.)*"
      | \\*["'].*
      | \S+
    )
    """
)


def redact_secrets(text: str, marker: str = "[redacted]") -> str:
    """Return `text` with URLs, tokens, keys and secret settings hidden.

    Order matters: the scheme rule must run before the generic setting rule, or
    the generic one eats only the scheme word.
    """
    text = _URL.sub(marker, text)
    text = _BEARER.sub(f"Bearer {marker}", text)
    text = _AUTH_SCHEME.sub(lambda m: f"{m.group(1)}{m.group(2)}{marker}", text)

    def hide_value(m: re.Match[str]) -> str:
        # `Authorization: Bearer <marker>`: the rules above hid what follows the
        # scheme word, so the word itself stays.
        if m.group(1).lower().startswith("authorization") and m.group(3).lower() in _SCHEMES:
            return m.group(0)
        return f"{m.group(1)}{m.group(2)}{marker}"

    text = _SECRET_SETTING.sub(hide_value, text)
    text = MV_TOKEN.sub(marker, text)
    text = _BARE_KEY.sub(marker, text)
    return text

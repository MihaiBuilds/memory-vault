"""
Checks on what a caller sends, shared by the REST API, the MCP tools and the
command line.

Each check returns why a value is refused, or None when it is fine. The message
names the field and never repeats the value.
"""

from __future__ import annotations

import re
import unicodedata

# The largest page offset the lists accept.
MAX_OFFSET = 2_147_483_647

# The longest a space name can be, so an unknown one is cut there when it is
# named in an answer.
SHOWN_NAME_LENGTH = 64

# How many names an MCP answer lists in each field, to keep an agent's context small.
MCP_NAMES_SHOWN = 20

# A NUL cannot be stored, and half a character (a lone surrogate) cannot even
# be encoded.
_HALF_A_CHARACTER = re.compile("[\ud800-\udfff]")
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")

# Everything but the printable ASCII characters other than the space.
_NOT_VISIBLE_ASCII = re.compile(r"[^\x21-\x7e]")

# The longest address of a model server.
ADDRESS_MAX_LENGTH = 2_048
# A login, a query or a fragment in an address, and what can pass for one.
_ADDRESS_REFUSES = frozenset("@?#\\")

TEXT_ONLY_WHITE_SPACE = "text must contain something other than white space."


def unstorable(field: str, value: object) -> str | None:
    """Refuse a NUL character or half a character."""
    if isinstance(value, str) and _UNSTORABLE.search(value):
        return f"{field} must not contain a NUL character or half a character."
    return None


def half_a_character(field: str, value: object) -> str | None:
    """Refuse half a character, for values that are never stored."""
    if isinstance(value, str) and _HALF_A_CHARACTER.search(value):
        return f"{field} must not contain half a character."
    return None


def unsendable_key(field: str, value: object) -> str | None:
    """Refuse a key that can't go into a request header as it is."""
    if isinstance(value, str) and _NOT_VISIBLE_ASCII.search(value):
        return f"{field} must not contain white space, control characters or non-ASCII characters."
    return None


def unusable_address(field: str, value: object) -> str | None:
    """Why `value` cannot be the address of a model server, or None.

    The text is judged as it was sent, not as it would be read.
    """
    if not isinstance(value, str):
        return None
    if len(value) > ADDRESS_MAX_LENGTH:
        return f"{field} must be at most {ADDRESS_MAX_LENGTH:,} characters."
    if any(c in _ADDRESS_REFUSES or c.isspace() or unicodedata.category(c) == "Cc" for c in value):
        return f"{field} must not contain @, ?, #, a backslash, white space or control characters."
    return None


def space_filter(field: str, value: str | list[str] | None) -> str | None:
    """Why `value` cannot say which spaces to read, or None.

    None means every space. An empty value is refused: it must neither widen the
    search to every space nor quietly find nothing.
    """
    if value is None:
        return None
    names = value if isinstance(value, list) else [value]
    if not names or any(isinstance(n, str) and not n.strip() for n in names):
        return f"{field} must not be empty. Leave it out to use every space."
    for name in names:
        problem = unstorable(field, name)
        if problem:
            return problem
    return None


def shown_names(names: list[str]) -> list[str]:
    """Unknown space names as an answer repeats them."""
    return [name[:SHOWN_NAME_LENGTH] for name in names]


def replace_half_characters(text: str) -> str:
    """`text` as it can always be encoded, for something that is sent back."""
    return _HALF_A_CHARACTER.sub("?", text)

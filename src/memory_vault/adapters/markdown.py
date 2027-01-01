"""
Markdown adapter — splits by headings, then by horizontal rules.

Sections over 500 words are further split by paragraphs.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import datetime

from .base import PartCounter, RawChunk, SourceAdapter, _split_long_text, short_field

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)", re.MULTILINE)
# White space and a run of marks. It starts only where the white space starts,
# so that a long run of it is looked at once.
_RULE_MARKS_RE = re.compile(r"(?<!\s)\s*(?:---+|\*\*\*+|___+)")
_SPACE_RE = re.compile(r"\s*")


class MarkdownAdapter(SourceAdapter):
    def __init__(self, default_speaker: str = "human") -> None:
        self._speaker = default_speaker

    def source_name(self) -> str:
        return "markdown"

    def parse(self, raw_input: str | bytes, source_path: str = "") -> list[RawChunk]:
        if isinstance(raw_input, bytes):
            raw_input = raw_input.decode("utf-8", errors="replace")

        chunks: list[RawChunk] = []
        chunk_index = 0
        counter = PartCounter()

        for heading, level, body in self._split_by_headings(raw_input):
            body = body.strip()
            if not body:
                if level:
                    counter.add()  # a heading with nothing under it
                continue

            base_meta = {
                "source_file": source_path,
                "source": "markdown",
                "heading": short_field(heading),
                "heading_level": level,
            }

            ts = _extract_date(heading)

            sections = 0
            for sub in _split_on_hr(body):
                sub = sub.strip()
                if not sub:
                    continue
                sections += 1
                counter.add()

                parts = _split_long_text(sub, max_words=500)
                for part_text in parts:
                    chunks.append(
                        RawChunk(
                            text=part_text,
                            speaker=self._speaker,
                            timestamp=ts,
                            chunk_index=chunk_index,
                            metadata={**base_meta, "source_msg_index": chunk_index},
                        )
                    )
                    chunk_index += 1

            if heading and not sections:
                counter.add()  # a heading with only rule lines under it

        return chunks

    def _split_by_headings(self, text: str) -> Iterator[tuple[str, int, str]]:
        """(heading, level, body) for each section, one at a time."""
        matches = _HEADING_RE.finditer(text)
        current = next(matches, None)

        if current is None:
            yield "", 0, text
            return

        pre = text[: current.start()].strip()
        if pre:
            yield "", 0, pre

        while current is not None:
            following = next(matches, None)
            end = following.start() if following else len(text)
            level = len(current.group(1))
            heading = current.group(2).strip()
            yield heading, level, text[current.end() : end].strip()
            current = following


def _split_on_hr(text: str) -> Iterator[str]:
    """The text between the rule lines, one part at a time.

    A rule line is three or more of one mark, alone on its line. The white space
    around it belongs to the rule. The time grows with the length of the text.
    """
    done = 0  # where the last rule ended
    for marks in _RULE_MARKS_RE.finditer(text):
        first_mark = _SPACE_RE.match(text, marks.start()).end()
        # The rule begins at the first line start in the white space before it.
        begin = max(marks.start(), done)
        if begin and text[begin - 1] != "\n":
            begin = text.find("\n", begin, first_mark) + 1
            if not begin:
                continue
        # And it ends at the last line end in the white space after it.
        space_end = _SPACE_RE.match(text, marks.end()).end()
        if space_end == len(text):
            end = space_end
        else:
            end = text.rfind("\n", marks.end(), space_end)
            if end < 0:
                continue
        yield text[done:begin]
        done = end
    yield text[done:]


def _extract_date(heading: str) -> datetime | None:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", heading)
    if m:
        try:
            return datetime.fromisoformat(m.group(1))
        except ValueError:
            pass
    return None

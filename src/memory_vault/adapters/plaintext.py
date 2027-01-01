"""
Plain text adapter — fallback for unrecognized file types.

Splits by paragraphs (double newlines) and horizontal rules (---).
Merges short paragraphs, splits long ones. Target: 100-500 words per chunk.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator

from .base import PartCounter, RawChunk, SourceAdapter, _split_long_text, _word_count

# White space and a run of dashes. It starts only where the white space starts,
# so that a long run of it is looked at once.
_RULE_MARKS_RE = re.compile(r"(?<!\s)\s+---+")
_SPACE_RE = re.compile(r"\s*")


class PlainTextAdapter(SourceAdapter):
    def __init__(self, default_speaker: str = "human") -> None:
        self._speaker = default_speaker

    def source_name(self) -> str:
        return "plaintext"

    def parse(self, raw_input: str | bytes, source_path: str = "") -> list[RawChunk]:
        if isinstance(raw_input, bytes):
            raw_input = raw_input.decode("utf-8", errors="replace")

        chunks: list[RawChunk] = []
        chunk_index = 0
        counter = PartCounter()

        for section in _sections(raw_input):
            section = section.strip()
            if not section:
                continue

            paragraphs = (p.strip() for p in _paragraphs(section) if p.strip())
            merged = self._merge_short(paragraphs, min_words=100, max_words=500)

            for block in merged:
                counter.add()
                parts = _split_long_text(block, max_words=500)
                for part in parts:
                    chunks.append(
                        RawChunk(
                            text=part,
                            speaker=self._speaker,
                            timestamp=None,
                            chunk_index=chunk_index,
                            metadata={
                                "source_file": source_path,
                                "source": "plaintext",
                                "source_msg_index": chunk_index,
                            },
                        )
                    )
                    chunk_index += 1

        return chunks

    @staticmethod
    def _merge_short(
        paragraphs: Iterable[str],
        min_words: int,
        max_words: int,
    ) -> Iterator[str]:
        current: list[str] = []
        current_wc = 0

        for para in paragraphs:
            wc = _word_count(para)

            if current_wc + wc > max_words and current:
                yield "\n\n".join(current)
                current, current_wc = [], 0

            current.append(para)
            current_wc += wc

            if current_wc >= min_words:
                yield "\n\n".join(current)
                current, current_wc = [], 0

        if current:
            yield "\n\n".join(current)


def _sections(text: str) -> Iterator[str]:
    """The text between the rule lines, one part at a time.

    A rule is a line end, any white space, three or more dashes and white space
    with a line end. The time grows with the length of the text.
    """
    done = 0  # where the last rule ended
    for marks in _RULE_MARKS_RE.finditer(text):
        first_dash = _SPACE_RE.match(text, marks.start()).end()
        begin = text.find("\n", max(marks.start(), done), first_dash)
        if begin < 0:
            continue
        space_end = _SPACE_RE.match(text, marks.end()).end()
        last_line_end = text.rfind("\n", marks.end(), space_end)
        if last_line_end < 0:
            continue
        yield text[done:begin]
        done = last_line_end + 1
    yield text[done:]


def _paragraphs(text: str) -> Iterator[str]:
    """`text.split("\\n\\n")`, one paragraph at a time."""
    start = 0
    while (end := text.find("\n\n", start)) >= 0:
        yield text[start:end]
        start = end + 2
    yield text[start:]

"""
Base classes for source adapters.

Every adapter converts a raw input (file contents, JSON, etc.)
into a list of RawChunks ready for embedding and storage.
"""

from __future__ import annotations

import hashlib
import json
import re
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime

# The most headings, sections or messages one file may have.
MAX_PARTS = 100_000
# The most characters one chunk may have.
MAX_CHUNK_CHARS = 1_000_000
# The most characters of a heading, title, id or sender that are stored.
MAX_FIELD_CHARS = 1_000

_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


class FileRefused(ValueError):
    """A file or text that cannot be stored as it is. The message says why."""


class PartCounter:
    """Counts the parts of one file while it is read, and refuses one too many."""

    def __init__(self) -> None:
        self.parts = 0

    def add(self, parts: int = 1) -> None:
        self.parts += parts
        if self.parts > MAX_PARTS:
            raise FileRefused("This file has too many parts. Split it into smaller files.")


def short_field(value):
    """A heading, title, id or sender, cut to the length that is stored."""
    if isinstance(value, str):
        return value[:MAX_FIELD_CHARS]
    if isinstance(value, dict | list):
        written = json.dumps(value)
        if len(written) > MAX_FIELD_CHARS:
            return written[:MAX_FIELD_CHARS]
    return value


def _cut_to_size(text: str) -> Iterator[str]:
    """`text` as pieces of at most MAX_CHUNK_CHARS that together are all of it.

    A piece ends at a line, sentence or word end where its later half has one.
    """
    start = 0
    while len(text) - start > MAX_CHUNK_CHARS:
        stop = start + MAX_CHUNK_CHARS
        half = start + MAX_CHUNK_CHARS // 2
        end = text.rfind("\n", half, stop) + 1
        if not end:
            for sentence in _SENTENCE_END.finditer(text, half, stop):
                end = sentence.end()
            end = end or text.rfind(" ", half, stop) + 1
        end = end or stop
        yield text[start:end]
        start = end
    yield text[start:]


@dataclass
class RawChunk:
    """A single chunk of text extracted from a source."""

    text: str
    speaker: str  # 'human', 'assistant', 'unknown'
    timestamp: datetime | None
    chunk_index: int
    metadata: dict = field(default_factory=dict)
    content_hash: str = ""

    def __post_init__(self) -> None:
        if not self.content_hash:
            self.content_hash = hashlib.sha256(self.text.encode()).hexdigest()


class SourceAdapter(ABC):
    """Abstract base for all source adapters."""

    @abstractmethod
    def parse(self, raw_input: str | bytes, source_path: str = "") -> list[RawChunk]:
        """Parse raw input into a list of RawChunks."""
        ...

    @abstractmethod
    def source_name(self) -> str:
        """Short identifier for this source type (e.g. 'markdown', 'plaintext')."""
        ...


def _word_count(text: str) -> int:
    return len(text.split())


def _split_long_text(
    text: str,
    max_words: int = 500,
    min_words: int = 100,
) -> list[str]:
    """Split text exceeding max_words into smaller pieces by paragraphs.

    No piece is longer than MAX_CHUNK_CHARS, whatever its number of words, and
    a piece of only white space is left out.
    """
    return [
        piece
        for part in _split_by_paragraphs(text, max_words)
        for piece in _cut_to_size(part)
        if piece.strip()
    ]


def _split_by_paragraphs(text: str, max_words: int) -> list[str]:
    if _word_count(text) <= max_words:
        return [text]

    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    chunks: list[str] = []
    current: list[str] = []
    current_wc = 0

    for para in paragraphs:
        para_wc = _word_count(para)

        if para_wc > max_words:
            if current:
                chunks.append("\n\n".join(current))
                current, current_wc = [], 0
            chunks.extend(_split_by_sentences(para, max_words))
            continue

        if current_wc + para_wc > max_words and current:
            chunks.append("\n\n".join(current))
            current, current_wc = [], 0

        current.append(para)
        current_wc += para_wc

    if current:
        chunks.append("\n\n".join(current))

    return chunks


def _split_by_words(text: str, max_words: int) -> list[str]:
    """Split on word boundaries, ignoring punctuation entirely.

    The floor under every other strategy. Paragraph and sentence splitting both
    need a boundary to cut on, and text can simply not have one — a wall of
    prose with no blank line and no terminator, minified content, a language
    this splitter has no rules for. Words always exist, so this always
    terminates and always respects the cap.
    """
    words = text.split()
    return [" ".join(words[i : i + max_words]) for i in range(0, len(words), max_words)]


def _split_by_sentences(text: str, max_words: int) -> list[str]:
    """Split by sentence boundaries, falling back to words when one is oversized."""
    import re

    sentences = re.split(r"(?<=[.!?])\s+", text)
    chunks: list[str] = []
    current: list[str] = []
    current_wc = 0

    for sent in sentences:
        sent_wc = _word_count(sent)

        # A single sentence over the cap has no sentence boundary to cut on, so
        # sentence splitting cannot help it. Previously it was appended whole
        # and `max_words` stopped being an upper bound — and because the flush
        # below is guarded on `current` being non-empty, an oversized FIRST
        # sentence escaped even when more text followed it.
        if sent_wc > max_words:
            if current:
                chunks.append(" ".join(current))
                current, current_wc = [], 0
            chunks.extend(_split_by_words(sent, max_words))
            continue

        if current_wc + sent_wc > max_words and current:
            chunks.append(" ".join(current))
            current, current_wc = [], 0
        current.append(sent)
        current_wc += sent_wc

    if current:
        chunks.append(" ".join(current))

    return chunks


def detect_adapter(file_path: str, content: str = "") -> SourceAdapter:
    """Auto-detect the right adapter for a file."""
    from memory_vault.adapters.claude import ClaudeJsonAdapter
    from memory_vault.adapters.markdown import MarkdownAdapter
    from memory_vault.adapters.plaintext import PlainTextAdapter

    path_lower = file_path.lower()

    if path_lower.endswith(".json"):
        # Check if it looks like Claude export JSON
        stripped = content.strip()
        if stripped.startswith("[") or stripped.startswith("{"):
            try:
                import json

                data = json.loads(stripped)
                # Claude export has chat_messages
                test = data if isinstance(data, list) else [data]
                if test and "chat_messages" in test[0]:
                    return ClaudeJsonAdapter()
            except (json.JSONDecodeError, KeyError, IndexError):
                # Not Claude JSON — fall through to PlainTextAdapter.
                pass
        return PlainTextAdapter()

    if path_lower.endswith(".md"):
        return MarkdownAdapter()

    return PlainTextAdapter()

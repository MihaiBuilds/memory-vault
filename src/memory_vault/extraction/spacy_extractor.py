"""
spaCy-based entity and relationship extraction.

Public surface:
    extract_entities(text) -> list[Entity]
    extract_relationships(entities, text) -> list[Relationship]
    NameReader(text) reads a text one piece at a time

All are synchronous. Callers in async code should wrap with
asyncio.to_thread to avoid blocking the event loop.

A text is read in pieces, so that memory does not grow with its length. Only
the finding of names is done this way: the stored text and its vector are of
the whole text.

The spaCy pipeline loads on the first extract_entities call that has text, not
at import. If spaCy or the en_core_web_sm model is missing or fails to load, that
call logs it once, and extract_entities returns empty lists from then on.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from memory_vault.logging_config import error_words

if TYPE_CHECKING:
    from spacy.language import Language

logger = logging.getLogger(__name__)

SPACY_MODEL = "en_core_web_sm"

# spaCy NER label → our entity type
_NER_LABEL_MAP = {
    "PERSON": "Person",
    "ORG": "Project",
    "PRODUCT": "Tool",
}

# Concept extraction thresholds
_MIN_CONCEPT_TOKENS = 2
_MIN_CONCEPT_OCCURRENCES = 2

# The most characters that are read for names at once.
MAX_PIECE_CHARS = 10_000
# A run without white space is cut every so many characters before it is read,
# so that each piece takes a bounded time.
MAX_RUN_CHARS = 200
# The most links one text gets. All of its names are kept.
MAX_LINKS = 100_000
# How long one text is read for names, not counting the waiting for a turn.
READ_SECONDS = 60.0

_SENTENCE_END = re.compile(r"[.!?]\s")
_WHITE_SPACE = re.compile(r"\s")


@dataclass
class Entity:
    name: str
    type: str  # "Person" | "Project" | "Tool" | "Concept"
    start: int
    end: int


@dataclass
class Relationship:
    source_name: str
    target_name: str
    type: str  # "related_to"; other types reserved for future extraction work


# Shared spaCy pipeline. None until the first call that needs it, and still None
# afterwards if that failed; _load_attempted tells those apart.
_nlp: Language | None = None
_load_attempted = False

# Extraction runs in worker threads, so several first calls can arrive at once.
_load_lock = threading.Lock()


def _get_nlp() -> Language | None:
    """Load the pipeline once, on first use. None if that failed.

    Importing spaCy and loading the model takes seconds, and the MCP server
    imports this module before it can answer `initialize`, so neither may
    happen at import time.
    """
    global _nlp, _load_attempted
    if _load_attempted:
        return _nlp

    with _load_lock:
        if _load_attempted:
            return _nlp
        try:
            import spacy

            _nlp = spacy.load(SPACY_MODEL)
        except ImportError as exc:
            logger.warning("spaCy not installed; entity extraction disabled (%s)", error_words(exc))
        except OSError as exc:
            logger.warning(
                "spaCy model %r not installed; extraction disabled. "
                "Install with: python -m spacy download %s (%s)",
                SPACY_MODEL,
                SPACY_MODEL,
                error_words(exc),
            )
        except Exception as exc:
            # A damaged model raises ValueError and others. Without this, every
            # save would repeat the whole load only to fail again.
            logger.error(
                "spaCy model %r failed to load; extraction disabled: %s",
                SPACY_MODEL,
                error_words(exc),
                exc_info=exc if logger.isEnabledFor(logging.DEBUG) else None,
            )
        # Set last: a reader that skips the lock must never see True before
        # _nlp has its final value.
        _load_attempted = True
        return _nlp


def _run_cuts(text: str) -> list[int]:
    """The places where runs without white space are cut, in order.

    A cut at `c` lies between `text[c - 1]` and `text[c]`.
    """
    long_run = re.compile(rf"(?<!\S)\S{{{MAX_RUN_CHARS + 1},}}")
    return [
        cut
        for run in long_run.finditer(text)
        for cut in range(run.start() + MAX_RUN_CHARS, run.end(), MAX_RUN_CHARS)
    ]


def _piece_end(text: str, start: int, cuts: list[int]) -> int:
    """Where the piece that begins at `start` ends.

    At the end of a paragraph, sentence, line or word in the later half of the
    piece if there is one, else at a cut in a long run.
    """
    stop = start + MAX_PIECE_CHARS
    if stop >= len(text):
        return len(text)
    half = start + MAX_PIECE_CHARS // 2
    found = text.rfind("\n\n", half, stop)
    if found >= 0:
        return found + 2
    last_sentence_end = 0
    for sentence in _SENTENCE_END.finditer(text, half, stop):
        last_sentence_end = sentence.end()
    if last_sentence_end:
        return last_sentence_end
    for mark in ("\n", " "):
        found = text.rfind(mark, half, stop)
        if found >= 0:
            return found + 1
    last_cut = bisect_right(cuts, stop)
    if last_cut and cuts[last_cut - 1] > half:
        return cuts[last_cut - 1]
    for place in range(stop - 1, start - 1, -1):
        if _WHITE_SPACE.match(text, place):
            return place + 1
    if last_cut and cuts[last_cut - 1] > start:
        return cuts[last_cut - 1]
    return stop


def _pieces(text: str, cuts: list[int]) -> Iterator[tuple[int, int]]:
    start = 0
    while start < len(text):
        end = _piece_end(text, start, cuts)
        yield start, end
        start = end


class NameReader:
    """Reads one text for names, a piece at a time.

    Call `read` for each pair from `pieces`, in order, then `entities`. What is
    "seen twice", or already found as a person, project or tool, is decided over
    all the pieces that were read, and offsets are places in the whole text.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self._cuts = _run_cuts(text)
        self.pieces = _pieces(text, self._cuts)
        # Where each piece that was read begins.
        self.piece_starts: list[int] = []
        self.characters_read = 0
        self.seconds = 0.0
        self._named: list[Entity] = []
        self._named_keys: set[str] = set()
        self._phrases: list[tuple[str, int, int]] = []  # (name, start, end)

    def read(self, start: int, end: int) -> bool:
        """Read the piece `text[start:end]`. False when names cannot be found."""
        nlp = _get_nlp()
        if nlp is None:
            return False
        began = time.monotonic()  # loading the pipeline is not reading
        cuts = self._cuts[bisect_right(self._cuts, start) : bisect_left(self._cuts, end)]
        bounds = [start, *cuts, end]
        # A space is put in at each cut, in the copy that is read.
        piece = " ".join(self.text[a:b] for a, b in zip(bounds, bounds[1:], strict=False))
        spaces = [cut - start + number for number, cut in enumerate(cuts)]

        def place(offset: int) -> int:
            return start + offset - bisect_left(spaces, offset)

        def touches_a_cut(first: int, last: int) -> bool:
            found = bisect_left(self._cuts, first)
            return found < len(self._cuts) and self._cuts[found] <= last

        doc = nlp(piece)

        # NER entities (PERSON, ORG, PRODUCT). Track the character spans we've
        # consumed so Concept extraction below can skip noun chunks that overlap
        # NER hits.
        ner_spans: list[tuple[int, int]] = []
        for ent in doc.ents:
            mapped_type = _NER_LABEL_MAP.get(ent.label_)
            if mapped_type is None:
                continue
            name = ent.text.strip()
            if not name:
                continue
            ner_spans.append((ent.start_char, ent.end_char))
            first, last = place(ent.start_char), place(ent.end_char)
            if touches_a_cut(first, last):
                continue
            self._named_keys.add(name.lower())
            self._named.append(Entity(name=name, type=mapped_type, start=first, end=last))

        # Concept candidates: noun chunks of at least _MIN_CONCEPT_TOKENS that
        # overlap no NER span.
        for np_chunk in doc.noun_chunks:
            if len(np_chunk) < _MIN_CONCEPT_TOKENS:
                continue
            if _overlaps_any(np_chunk.start_char, np_chunk.end_char, ner_spans):
                continue
            name = np_chunk.text.strip()
            if not name:
                continue
            first, last = place(np_chunk.start_char), place(np_chunk.end_char)
            if not touches_a_cut(first, last):
                self._phrases.append((name, first, last))

        self.piece_starts.append(start)
        self.characters_read = end
        self.seconds += time.monotonic() - began
        return True

    def entities(self) -> list[Entity]:
        """One Entity per occurrence: people, projects and tools, then concepts.

        A noun phrase is a Concept when it appears at least
        _MIN_CONCEPT_OCCURRENCES times, counted without regard to case, and then
        every occurrence is returned with its own offsets. One already recorded
        under a real type is left to that type: adding a Concept for the same
        phrase would split one thing into two graph nodes.
        """
        counts = Counter(name.lower() for name, _, _ in self._phrases)
        entities = list(self._named)
        for name, start, end in self._phrases:
            key = name.lower()
            if counts[key] >= _MIN_CONCEPT_OCCURRENCES and key not in self._named_keys:
                entities.append(Entity(name=name, type="Concept", start=start, end=end))
        return entities


def extract_entities(text: str) -> list[Entity]:
    """Extract entities from a text, one Entity per occurrence.

    Entity *identity* is still case-insensitive name + type — the graph writer
    upserts on that, so repeated mentions resolve to one node. What is not
    collapsed is the occurrences: each hit keeps its own offsets, so
    `entity_mentions` records where in the text the entity actually appears.

    Types: Person, Project, Tool, Concept. The whole text is read, with no time
    limit; the time limit belongs to the caller that reads piece by piece.
    """
    if not text:
        return []
    reader = NameReader(text)
    for start, end in reader.pieces:
        if not reader.read(start, end):
            return []
    return reader.entities()


def extract_relationships(
    entities: list[Entity], text: str, piece_starts: list[int] | None = None
) -> list[Relationship]:
    """Extract entity-to-entity relationships within each piece of a text.

    Auto-extracts only `related_to` — co-occurrence of two distinct entities in
    the same piece, at most MAX_LINKS for the whole text. Order is lexicographic
    on (source_name, target_name) for determinism; undirected semantics.

    `piece_starts` are the pieces that were read; without it, those of `text`.
    Before each piece the links still free are divided by the pieces still to
    come, this one included, so an unused share goes to the later pieces. A pair
    that an earlier piece has costs nothing. Names are ordered by their first
    place in the piece; neighbours are paired first, then names two apart, and
    so on until the share is used. The full list of pairs is never built.
    """
    if len(entities) < 2:
        return []
    if piece_starts is None:
        piece_starts = [start for start, _ in _pieces(text, _run_cuts(text))] or [0]

    # Names are one entity when they differ only in letter case: the entity
    # identity is case-insensitive, so a pair of them would be an edge from the
    # entity to itself. Each gets a number and keeps its first spelling.
    numbers: dict[str, int] = {}
    spellings: list[str] = []
    # For each piece: name number -> its first place there.
    pieces: list[dict[int, int]] = [{} for _ in piece_starts]
    for entity in entities:
        key = entity.name.lower()
        number = numbers.get(key)
        if number is None:
            number = numbers[key] = len(spellings)
            spellings.append(entity.name)
        here = pieces[max(bisect_right(piece_starts, entity.start) - 1, 0)]
        if entity.start < here.get(number, entity.start + 1):
            here[number] = entity.start

    # A pair is one int: the lower number above the higher one.
    paired = np.empty(0, dtype=np.int64)
    free = MAX_LINKS
    for index, here in enumerate(pieces):
        share = free // (len(pieces) - index)
        ordered = np.fromiter(sorted(here, key=here.__getitem__), dtype=np.int64, count=len(here))
        found: list[np.ndarray] = []
        used = 0
        for apart in range(1, len(ordered)):
            if used >= share:
                break
            one, other = ordered[:-apart], ordered[apart:]
            keys = (np.minimum(one, other) << 32) | np.maximum(one, other)
            if len(paired):
                at = np.minimum(np.searchsorted(paired, keys), len(paired) - 1)
                keys = keys[paired[at] != keys]
            keys = keys[: share - used]
            found.append(keys)
            used += len(keys)
        if used:
            paired = np.sort(np.concatenate([paired, *found]))
            free -= used

    relationships: list[Relationship] = []
    for key in paired.tolist():
        source, target = sorted((spellings[key >> 32], spellings[key & 0xFFFFFFFF]))
        relationships.append(
            Relationship(source_name=source, target_name=target, type="related_to")
        )
    return relationships


def _overlaps_any(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    """True if [start, end) overlaps any (s, e) in spans."""
    for s, e in spans:
        if start < e and s < end:
            return True
    return False

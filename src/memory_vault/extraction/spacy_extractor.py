"""
spaCy-based entity and relationship extraction.

Public surface:
    extract_entities(text) -> list[Entity]
    extract_relationships(entities, text) -> list[Relationship]

Both are synchronous. Callers in async code should wrap with
asyncio.to_thread to avoid blocking the event loop.

The spaCy pipeline loads on the first extract_entities call that has text, not
at import. If spaCy or the en_core_web_sm model is missing or fails to load, that
call logs it once, and extract_entities returns empty lists from then on.
"""

from __future__ import annotations

import logging
import threading
from collections import Counter
from dataclasses import dataclass
from itertools import combinations
from typing import TYPE_CHECKING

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


def extract_entities(text: str) -> list[Entity]:
    """Extract entities from a chunk of text, one Entity per occurrence.

    Entity *identity* is still case-insensitive name + type — the graph writer
    upserts on that, so repeated mentions resolve to one node. What is no
    longer collapsed is the occurrences: each hit keeps its own offsets, so
    `entity_mentions` records where in the chunk the entity actually appears
    rather than only where it first appeared.

    Returned in first-occurrence order. Types: Person, Project, Tool, Concept.
    """
    if not text:
        return []
    nlp = _get_nlp()
    if nlp is None:
        return []

    doc = nlp(text)

    entities: list[Entity] = []
    seen: set[tuple[str, str]] = set()

    # NER entities (PERSON, ORG, PRODUCT).
    # Track the character spans we've consumed so Concept extraction
    # can skip noun chunks that overlap NER hits.
    ner_spans: list[tuple[int, int]] = []
    for ent in doc.ents:
        mapped_type = _NER_LABEL_MAP.get(ent.label_)
        if mapped_type is None:
            continue
        name = ent.text.strip()
        if not name:
            continue
        key = (name.lower(), mapped_type)
        ner_spans.append((ent.start_char, ent.end_char))
        # `seen` still tracks identity so Concept extraction below does not
        # re-add something already found as a Person or Tool. It no longer
        # skips the entity itself: every occurrence gets its own offsets, and
        # the writer upserts them onto one node.
        seen.add(key)
        entities.append(Entity(name=name, type=mapped_type, start=ent.start_char, end=ent.end_char))

    # Concept extraction: noun chunks ≥ _MIN_CONCEPT_TOKENS that appear
    # ≥ _MIN_CONCEPT_OCCURRENCES times, lowercased for counting, first-seen
    # casing preserved for display, skipping any that overlap NER spans.
    concept_chunks: list[tuple[str, int, int]] = []  # (text, start, end)
    for np in doc.noun_chunks:
        if len(np) < _MIN_CONCEPT_TOKENS:
            continue
        if _overlaps_any(np.start_char, np.end_char, ner_spans):
            continue
        name = np.text.strip()
        if name:
            concept_chunks.append((name, np.start_char, np.end_char))

    counts = Counter(name.lower() for name, _, _ in concept_chunks)

    # The occurrence threshold decides whether a noun chunk is a Concept at
    # all; it is a property of the phrase, not of any one hit. So the count
    # gates admission, and then every occurrence of an admitted phrase is
    # emitted with its own offsets.
    ner_names = {name for name, _type in seen}

    for name, start, end in concept_chunks:
        key = name.lower()
        if counts[key] < _MIN_CONCEPT_OCCURRENCES:
            continue
        if key in ner_names:
            # Already recorded under a real type by the NER pass. Adding a
            # Concept node for the same phrase would split one thing into two
            # graph nodes.
            continue
        entities.append(Entity(name=name, type="Concept", start=start, end=end))

    return entities


def extract_relationships(entities: list[Entity], text: str) -> list[Relationship]:
    """Extract entity-to-entity relationships within a chunk.

    Auto-extracts only `related_to` — co-occurrence of any two distinct
    entities within the same chunk. Order is lexicographic on
    (source_name, target_name) for determinism; undirected semantics.

    `text` is accepted but unused — reserved for future directional or
    proximity-based extraction.
    """
    if len(entities) < 2:
        return []

    # Use a set of frozensets for dedup against the already-lexicographically-ordered pairs.
    relationships: list[Relationship] = []
    seen_pairs: set[frozenset[str]] = set()

    for a, b in combinations(entities, 2):
        # Names are one entity when they differ only in letter case: the
        # entity identity is case-insensitive, so a pair of them would be an
        # edge from the entity to itself.
        if a.name.lower() == b.name.lower():
            continue
        pair = frozenset((a.name.lower(), b.name.lower()))
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        source, target = sorted((a.name, b.name))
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

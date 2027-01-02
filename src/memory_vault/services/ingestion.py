"""
Ingestion pipeline — async queue that processes files into chunks.

Pipeline per file: read → detect adapter → parse → batch embed → insert.
Uses asyncio.PriorityQueue with configurable concurrency.

Names are found after the chunks are stored. Reading files, embedding and
reading for names each take turns in the process (see `services/turns.py`).
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path

import numpy as np
import psycopg
from psycopg import AsyncConnection

from memory_vault.adapters.base import FileRefused, RawChunk, detect_adapter
from memory_vault.config import settings
from memory_vault.extraction import (
    extract_relationships,
    spacy_extractor,
    write_graph_for_chunk,
)
from memory_vault.models.db import execute_query, fetch_all, fetch_one, get_pool
from memory_vault.services.embedding import embed_batch
from memory_vault.services.turns import run_in_turn

logger = logging.getLogger(__name__)

# Said after an answer, each only when it applies.
READ_IN_PART = (
    "Only the first part was read for names. The whole text is stored and can be searched."
)
LOOKED_AGAIN = "Nothing new was stored. Names were looked for again."

TOO_MANY_WORDS = (
    "This text has too many different words for the keyword index. Split it into smaller parts."
)

# The most that is embedded in one turn: searches and other texts come between.
_EMBED_CHARS = 1_000_000


def note(*, looked_again: bool = False, partial: bool = False) -> str | None:
    """The sentences an answer adds, or None."""
    said = [LOOKED_AGAIN] * looked_again + [READ_IN_PART] * partial
    return " ".join(said) or None


def with_note(message: str, added: str | None) -> str:
    """`message` with `added` at its end."""
    if not added:
        return message
    end = "" if message.endswith((".", "!", "?")) else "."
    return f"{message}{end} {added}"


@contextlib.contextmanager
def refusing_too_many_words() -> Iterator[None]:
    """Turn the keyword index's refusal of a text into one that says why.

    Recognised by the code and by the function that failed, not by the words of
    the error, which depend on the database's language.
    """
    try:
        yield
    except psycopg.errors.ProgramLimitExceeded as error:
        if "chunks_tsv_trigger" not in (error.diag.context or ""):
            raise
        raise FileRefused(TOO_MANY_WORDS) from None


def _shown_in_log(job: IngestionJob, kind: str = "") -> str:
    """How a job is named in the log.

    A file on the command line by its path. An upload not at all: the end of
    its temporary path comes from the name the caller gave the file.
    """
    if job.source_name is None:
        return f"{kind}file: {job.file_path}"
    return f"an {kind}upload"


MAX_WORKERS = 5


class Priority(IntEnum):
    REALTIME = 0
    HIGH = 1
    BATCH = 2


@dataclass
class IngestionStats:
    queued: int = 0
    active: int = 0
    completed: int = 0
    failed: int = 0
    chunks_created: int = 0
    errors: list[str] = field(default_factory=list)
    # What the files' answers add, for a caller that reads no single job.
    notes: list[str] = field(default_factory=list)


# Jobs of the same priority are taken in the order they were created.
_JOB_ORDER = itertools.count()


@dataclass(order=True)
class IngestionJob:
    priority: int
    sequence: int = field(init=False, default_factory=lambda: next(_JOB_ORDER))
    file_path: str = field(compare=False)
    space_id: int = field(compare=False)
    # What to record as the chunk's source. Uploads read from a temporary file
    # that is deleted when the request ends, so the path they ingest from is
    # not a durable identifier — the original filename is. None means "use
    # file_path", which is what CLI and directory ingestion want.
    source_name: str | None = field(default=None, compare=False)
    # How the job ended, filled in by the pipeline.
    chunks_created: int = field(default=0, compare=False)
    only_white_space: bool = field(default=False, compare=False)
    nothing_to_store: bool = field(default=False, compare=False)
    # A memory of this file was read for part of its text only.
    partial: bool = field(default=False, compare=False)
    # A memory that was stored before, without names, was read for them again.
    looked_again: bool = field(default=False, compare=False)
    error: Exception | None = field(default=None, compare=False)

    @property
    def note(self) -> str | None:
        """The sentences the answer for this file adds, or None."""
        return note(
            looked_again=self.looked_again and not self.chunks_created,
            partial=self.partial,
        )


class IngestionPipeline:
    """Async pipeline that ingests files into the vector database."""

    def __init__(self, max_workers: int = MAX_WORKERS) -> None:
        self._queue: asyncio.PriorityQueue[IngestionJob] = asyncio.PriorityQueue()
        self._max_workers = max_workers
        self._workers: list[asyncio.Task] = []
        self._stats = IngestionStats()
        self._running = False

    @property
    def stats(self) -> IngestionStats:
        return self._stats

    def enqueue(
        self,
        file_path: str,
        space_id: int,
        priority: Priority = Priority.BATCH,
        source_name: str | None = None,
    ) -> IngestionJob:
        """Queue one file. The returned job holds its result after the run."""
        job = IngestionJob(
            priority=priority,
            file_path=file_path,
            space_id=space_id,
            source_name=source_name,
        )
        self._queue.put_nowait(job)
        self._stats.queued += 1
        return job

    async def start(self) -> None:
        self._running = True
        for i in range(self._max_workers):
            task = asyncio.create_task(self._worker(i))
            self._workers.append(task)

    async def drain(self) -> IngestionStats:
        await self._queue.join()
        self._running = False
        for task in self._workers:
            task.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        return self._stats

    async def run_all(self) -> IngestionStats:
        await self.start()
        return await self.drain()

    async def _worker(self, worker_id: int) -> None:
        while self._running:
            try:
                job = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            self._stats.active += 1
            self._stats.queued -= 1

            try:
                await self._process_file(job)
                self._stats.completed += 1
                if job.note:
                    self._stats.notes.append(job.note)
            except Exception as e:
                job.error = e
                self._stats.failed += 1
                self._stats.errors.append(f"{job.file_path}: {e}")
                if isinstance(e, FileRefused):
                    logger.info("Refused %s", _shown_in_log(job))
                else:
                    logger.exception("Worker %d failed on %s", worker_id, _shown_in_log(job))
            finally:
                self._stats.active -= 1
                self._queue.task_done()

    async def _process_file(self, job: IngestionJob) -> None:
        space_id = job.space_id

        raw_chunks = await run_in_turn("files", _read_and_parse, job)
        if raw_chunks is None:
            job.only_white_space = True
            logger.warning("Skipping %s", _shown_in_log(job, "empty "))
            return

        if not raw_chunks:
            job.nothing_to_store = True
            logger.warning("No chunks produced from %s", _shown_in_log(job))
            return

        embeddings = await _embed_in_groups([c.text for c in raw_chunks])

        # One transaction for the whole file. Committing per chunk left the
        # earlier chunks behind when a later one failed, and retrying the file
        # then appended a second copy of everything already stored (#115).
        pool = await get_pool()
        inserted: list[tuple[str, str]] = []
        stored_before: list[RawChunk] = []
        with refusing_too_many_words():
            async with pool.connection() as conn:
                async with conn.transaction():
                    for chunk, emb in zip(raw_chunks, embeddings, strict=True):
                        chunk_id = await self._insert_chunk(conn, chunk, emb, space_id)
                        if chunk_id is not None:
                            inserted.append((chunk_id, chunk.text))
                        else:
                            stored_before.append(chunk)

        job.chunks_created = len(inserted)
        self._stats.chunks_created += len(inserted)

        # Extraction runs after the chunks are durable, and deliberately
        # outside the transaction: it is best-effort, and a failure in it must
        # not roll back a file that stored correctly.
        nameless = await _without_names(stored_before, space_id)
        job.looked_again = bool(nameless)
        for chunk_id, text in inserted + nameless:
            if await _run_extraction(chunk_id, text, space_id):
                job.partial = True

    async def _insert_chunk(
        self,
        conn: AsyncConnection,
        chunk: RawChunk,
        embedding: np.ndarray,
        space_id: int,
    ) -> str | None:
        """Insert one chunk on the caller's connection.

        Returns the new chunk's id, or None when this chunk of this file was
        already stored — the retry case, which migration 005 turns into a
        no-op instead of a duplicate.
        """
        chunk_id = str(uuid.uuid4())
        source_file = chunk.metadata.get("source_file", "")
        # The identity markers migration 005 indexes. Persisting them is what
        # lets a retry recognise work it already did; without them every retry
        # looks like fresh content.
        metadata = {
            **chunk.metadata,
            "content_hash": chunk.content_hash,
            "source_file": source_file,
        }
        meta_json = json.dumps(metadata, default=str)

        cur = await conn.execute(
            """INSERT INTO chunks
                   (id, space_id, content, embedding, source, speaker,
                    metadata, chunk_index, created_at)
               VALUES (%s, %s, %s, %s::vector, %s, %s, %s::jsonb, %s, COALESCE(%s, now()))
               ON CONFLICT (space_id, (metadata->>'source_file'), chunk_index,
                            (metadata->>'content_hash'))
                   WHERE metadata->>'content_hash' IS NOT NULL
                     AND metadata->>'source_file' IS NOT NULL
                   DO NOTHING
               RETURNING id""",
            (
                chunk_id,
                space_id,
                chunk.text,
                str(embedding.tolist()),
                source_file,
                chunk.speaker,
                meta_json,
                chunk.chunk_index,
                chunk.timestamp,
            ),
        )
        row = await cur.fetchone()
        return chunk_id if row else None


def _read_and_parse(job: IngestionJob) -> list[RawChunk] | None:
    """The chunks of a job's file. None for a file of only white space."""
    raw = Path(job.file_path).read_text(encoding="utf-8", errors="replace")
    if not raw.strip():
        return None

    # Detection reads the real path — it needs the extension of the file
    # actually on disk. What gets recorded as the source is the logical
    # name when one was supplied, because an upload's temporary path stops
    # existing the moment the request ends.
    adapter = detect_adapter(job.file_path, content=raw)
    return adapter.parse(raw, source_path=job.source_name or job.file_path)


async def _embed_in_groups(texts: list[str]) -> list[np.ndarray]:
    """One vector per text, kept in a compact form.

    Each turn embeds one batch of the model, of at most `_EMBED_CHARS` characters,
    so a search does not wait long for the model.
    """
    vectors: list[np.ndarray] = []
    start = 0
    while start < len(texts):
        end, size = start + 1, len(texts[start])
        while (
            end < len(texts)
            and end - start < settings.embedding_batch_size
            and size + len(texts[end]) <= _EMBED_CHARS
        ):
            size += len(texts[end])
            end += 1
        group = await run_in_turn("embedding", embed_batch, texts[start:end])
        vectors.extend(np.asarray(group, dtype=np.float32))
        start = end
    return vectors


async def _without_names(chunks: list[RawChunk], space_id: int) -> list[tuple[str, str]]:
    """(id, text) of the memories these parts of one file are stored as, that have no names.

    A forgotten memory stays as it is.
    """
    if not chunks:
        return []
    # All parts of one file have its name. It is sent once: it can be long, and the
    # parts many.
    rows = await fetch_all(
        """SELECT c.id, k.place
           FROM unnest(%s::int[], %s::text[])
                    WITH ORDINALITY AS k(chunk_index, content_hash, place)
           JOIN chunks c
             ON c.space_id = %s
            AND (c.metadata->>'source_file') = %s
            AND c.chunk_index = k.chunk_index
            AND (c.metadata->>'content_hash') = k.content_hash
           WHERE c.metadata->>'content_hash' IS NOT NULL
             AND c.metadata->>'source_file' IS NOT NULL
             AND (c.metadata->>'forgotten')::boolean IS NOT TRUE
             AND NOT EXISTS (SELECT 1 FROM entity_mentions m WHERE m.chunk_id = c.id)
           ORDER BY k.place""",
        (
            [c.chunk_index for c in chunks],
            [c.content_hash for c in chunks],
            space_id,
            chunks[0].metadata.get("source_file", ""),
        ),
    )
    return [(str(r["id"]), chunks[r["place"] - 1].text) for r in rows]


async def ingest_text(
    text: str,
    space: str = "default",
    source: str = "api",
    speaker: str | None = None,
) -> str:
    """Quick-ingest a single text string. Returns the chunk ID."""
    chunk_id, _partial = await store_text(text, space, source, speaker)
    return chunk_id


async def store_text(
    text: str,
    space: str = "default",
    source: str = "api",
    speaker: str | None = None,
) -> tuple[str, bool]:
    """`ingest_text`, also saying whether only the first part was read for names."""
    from memory_vault.services.embedding import embed

    # Resolve space name to ID
    row = await fetch_one("SELECT id FROM memory_spaces WHERE name = %s", (space,))
    if not row:
        raise ValueError(f"Unknown space: {space}")

    space_id = row["id"]
    chunk_id = str(uuid.uuid4())
    embedding = await run_in_turn("embedding", embed, text)

    with refusing_too_many_words():
        await execute_query(
            """INSERT INTO chunks (id, space_id, content, embedding, source, speaker, chunk_index)
               VALUES (%s, %s, %s, %s::vector, %s, %s, 0)""",
            (chunk_id, space_id, text, str(embedding), source, speaker),
        )

    partial = await _run_extraction(chunk_id, text, space_id)
    return chunk_id, partial


async def _find_names(chunk_id: str, text: str) -> tuple[list, list, bool]:
    """Read `text` for names, a piece per turn, for at most READ_SECONDS.

    Returns the entities, the links between them, and whether only the first
    part of the text was read.
    """
    reader = spacy_extractor.NameReader(text)
    partial = False
    for start, end in reader.pieces:
        if reader.piece_starts and reader.seconds >= spacy_extractor.READ_SECONDS:
            partial = True
            logger.info(
                "Names of chunk %s: only %s of %s characters were read, in %.1f seconds",
                chunk_id,
                reader.characters_read,
                len(text),
                reader.seconds,
            )
            break
        if not await run_in_turn("names", reader.read, start, end):
            return [], [], False

    def what_was_found() -> tuple[list, list]:
        entities = reader.entities()
        return entities, extract_relationships(entities, text, reader.piece_starts)

    entities, relationships = await asyncio.to_thread(what_was_found)
    return entities, relationships, partial


async def _run_extraction(chunk_id: str, text: str, space_id: int) -> bool:
    """Find the names of a stored memory, then persist the graph writes.

    Returns whether only the first part of the text was read. Swallows
    exceptions — the chunk is already committed; extraction is best-effort.
    Graph-writer handles its own transaction boundary and logs internally on
    failure.
    """
    try:
        entities, relationships, partial = await _find_names(chunk_id, text)
    except Exception:
        logger.exception(
            "Extraction failed for chunk %s — graph data absent, chunk retained",
            chunk_id,
        )
        return False

    await write_graph_for_chunk(chunk_id, space_id, entities, relationships)
    return partial

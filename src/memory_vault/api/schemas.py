"""Pydantic request/response models for the REST API."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from memory_vault import input_checks
from memory_vault.config import QUERY_MAX_LENGTH
from memory_vault.services.search import clean_query_text

CHAT_QUESTION_MAX_LENGTH = 8_000
CHAT_TURN_MAX_LENGTH = 32_000
LLM_API_KEY_MAX_LENGTH = 4_096

_UNKNOWN_SPACES = "Space names asked for that do not exist. Empty when all are known."


def _refuse(problem: str | None) -> None:
    if problem:
        raise PydanticCustomError("value_error", problem)


def _cleaned(value: Any, limit: int) -> Any:
    """Text that is only searched with: half a character counts as a space.

    Text over the length limit is cleaned as a copy cut to one character past
    the limit, so the work stays bounded and the text is still too long.
    """
    if not isinstance(value, str):
        return value
    return clean_query_text(value if len(value) <= limit else value[: limit + 1])


# A field the model does not know is refused, and the error would echo its name
# and value. Both are replaced before the check, so a lone surrogate in them
# cannot turn the 422 into a server error, and a long value is not sent back.
# Comments, not docstrings, so that /docs does not show these notes.
class _KnownFieldsOnly(BaseModel):
    # A field that is not listed is an error, not ignored: `space` instead of
    # `spaces` would otherwise search every space without a word.
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _unknown_fields_are_not_echoed(cls, data):
        if not isinstance(data, dict):
            return data
        known = cls.model_fields
        return {
            (k if k in known else str(k).encode("utf-8", "replace").decode("utf-8")[:64]): (
                v if k in known else None
            )
            for k, v in data.items()
        }


def _space_list(value: Any) -> Any:
    if isinstance(value, list):
        _refuse(input_checks.space_filter("spaces", value))
    return value


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


class HealthResponse(BaseModel):
    status: str = Field(..., examples=["ok"])
    database: str = Field(..., examples=["connected"])
    embedding_model: str = Field(..., examples=["all-MiniLM-L6-v2"])
    version: str = Field(..., examples=["0.4.0"])


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


class SearchRequest(_KnownFieldsOnly):
    # 8 KB cap: protects the embedding model from oversized inputs without
    # constraining real-world questions (largest natural query observed in
    # internal use is ~500 chars).
    query: str = Field(
        ...,
        min_length=1,
        max_length=QUERY_MAX_LENGTH,
        examples=["how does hybrid search work"],
    )
    spaces: list[str] | None = Field(default=None, examples=[["default"]])
    since: str | None = Field(default=None, examples=["2026-01-01"])
    limit: int = Field(default=10, ge=1, le=50)
    # HNSW search breadth for this query only. Omit to use the server default
    # (40). Higher values search more of the index — better recall, slower
    # query — which is worth reaching for on a large or noisy corpus. Bounded
    # here as well as in the service so an out-of-range value is a 422 rather
    # than a silent clamp.
    ef_search: int | None = Field(default=None, ge=1, le=1000, examples=[100])

    _check_spaces = field_validator("spaces", mode="before")(_space_list)

    @field_validator("since", mode="before")
    @classmethod
    def _whole_characters(cls, value):
        _refuse(input_checks.half_a_character("since", value))
        return value


class SearchHit(BaseModel):
    chunk_id: str
    content: str
    similarity: float
    space: str
    speaker: str | None = None
    source: str | None = None
    created_at: datetime | None = None
    metadata: dict[str, Any] = {}


class SearchResponse(BaseModel):
    results: list[SearchHit]
    total_results: int
    query_variations: list[str]
    query_time_ms: int
    unknown_spaces: list[str] = Field(default_factory=list, description=_UNKNOWN_SPACES)


class SearchQualityResponse(BaseModel):
    """How well recent searches have been matching.

    Computed from searches that actually happened rather than from a probe
    query, so it reflects what people asked rather than what a synthetic
    benchmark would.
    """

    queries: int = Field(description="Searches in the window.")
    window_hours: int
    avg_top_similarity: float | None = Field(
        default=None,
        description=(
            "Mean best-match score across those searches. None when nothing has been searched yet."
        ),
    )
    weak_matches: int = Field(
        default=0,
        description="Searches whose best match was below the weak threshold.",
    )
    empty_results: int = Field(default=0, description="Searches that returned nothing at all.")
    weak_threshold: float = Field(description="The score below which a best match counts as weak.")


# ---------------------------------------------------------------------------
# Chunks
# ---------------------------------------------------------------------------


class ChunkSummary(BaseModel):
    chunk_id: str
    content: str
    space: str
    source: str | None = None
    speaker: str | None = None
    importance: float
    created_at: datetime | None = None
    metadata: dict[str, Any] = {}


class ChunkList(BaseModel):
    chunks: list[ChunkSummary]
    total: int
    limit: int
    offset: int
    unknown_spaces: list[str] = Field(default_factory=list, description=_UNKNOWN_SPACES)


class ForgetResponse(BaseModel):
    success: bool
    chunk_id: str
    message: str


class ChunkMoveRequest(BaseModel):
    target_space: str = Field(
        ...,
        min_length=1,
        max_length=64,
        examples=["archive"],
        description="Name of an existing space to move the memory into.",
    )

    @field_validator("target_space", mode="before")
    @classmethod
    def _storable(cls, value):
        _refuse(input_checks.unstorable("target_space", value))
        return value


class ChunkMoveResponse(BaseModel):
    success: bool
    chunk_id: str
    from_space: str
    to_space: str
    moved: bool
    message: str


# ---------------------------------------------------------------------------
# Spaces
# ---------------------------------------------------------------------------


class SpaceInfo(BaseModel):
    name: str
    description: str | None = None
    chunk_count: int


class SpaceList(BaseModel):
    spaces: list[SpaceInfo]


class SpaceCreateRequest(BaseModel):
    name: str = Field(
        ...,
        min_length=1,
        max_length=64,
        pattern=r"^[a-z0-9][a-z0-9-]*$",
        examples=["work", "side-projects"],
        description="Lowercase letters, digits, and hyphens only. Must start with letter or digit.",
    )
    description: str | None = Field(default=None, max_length=500)

    @field_validator("description", mode="before")
    @classmethod
    def _storable(cls, value):
        _refuse(input_checks.unstorable("description", value))
        return value


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------


class IngestTextRequest(_KnownFieldsOnly):
    text: str = Field(..., min_length=1, max_length=1_000_000)
    space: str = Field(default="default")
    source: str = Field(default="api")
    speaker: str | None = None

    @field_validator("text", "space", "source", "speaker", mode="before")
    @classmethod
    def _storable(cls, value, info):
        _refuse(input_checks.unstorable(info.field_name, value))
        return value

    @field_validator("text")
    @classmethod
    def _says_something(cls, value):
        if not value.strip():
            _refuse(input_checks.TEXT_ONLY_WHITE_SPACE)
        return value


class IngestResponse(BaseModel):
    stored: bool
    chunk_id: str | None = None
    chunks_created: int = 0
    message: str


class IngestFileResult(BaseModel):
    """What happened to one file in a batch upload."""

    filename: str
    stored: bool = Field(description="Whether the file added at least one new memory.")
    chunks_created: int = Field(default=0, description="How many memories the file added.")
    error: str | None = Field(
        default=None,
        description="Why this file was not ingested. Null when it was, or when it was stored before.",
    )
    note: str | None = Field(
        default=None,
        description="Something to know about how this file was read for names. Usually null.",
    )


class IngestFilesResponse(BaseModel):
    """Per-file outcomes for a batch upload.

    Reported per file rather than as a single verdict: a batch where one file
    is malformed should still store the rest, and the caller needs to know
    which one to fix rather than being told the upload failed.
    """

    files: list[IngestFileResult] = Field(description="One entry per file, in upload order.")
    files_succeeded: int
    files_unchanged: int = Field(description="Files that were stored before under the same name.")
    files_failed: int
    chunks_created: int
    message: str


# ---------------------------------------------------------------------------
# Knowledge graph
# ---------------------------------------------------------------------------


class EntityMergeRequest(BaseModel):
    """Fold one entity into another.

    Both must be in the same space. The loser is deleted; everything pointing
    at it is repointed at the winner.
    """

    winner_id: UUID = Field(description="The entity to keep.")
    loser_id: UUID = Field(description="The entity to fold in and delete.")


class EntityMergeResponse(BaseModel):
    winner_id: str
    winner_name: str
    merged_name: str = Field(description="Name of the entity that was folded in.")
    mentions_moved: int
    relationships_moved: int
    duplicate_mentions_dropped: int = Field(
        default=0,
        description=(
            "Mentions discarded because the winner already had one at the same "
            "place in the same memory."
        ),
    )
    self_relationships_dropped: int = Field(
        default=0,
        description=(
            "Relationships between the two entities, discarded because after "
            "merging they would point an entity at itself."
        ),
    )
    message: str


class EntitySummary(BaseModel):
    id: str
    name: str
    type: str
    space: str
    mention_count: int
    created_at: datetime | None = None


class EntityList(BaseModel):
    entities: list[EntitySummary]
    total: int
    limit: int
    offset: int
    unknown_spaces: list[str] = Field(default_factory=list, description=_UNKNOWN_SPACES)


class EntityMention(BaseModel):
    chunk_id: str
    start_offset: int
    end_offset: int
    chunk_preview: str


class RelatedEntity(BaseModel):
    id: str
    name: str
    type: str
    co_mention_count: int


class EntityDetail(BaseModel):
    id: str
    name: str
    type: str
    space: str
    mention_count: int
    created_at: datetime | None = None
    mentions: list[EntityMention]
    related: list[RelatedEntity]


class RelationshipRow(BaseModel):
    id: str
    source_entity_id: str
    target_entity_id: str
    source_name: str
    target_name: str
    type: str
    chunk_id: str | None = None
    created_at: datetime | None = None


class RelationshipList(BaseModel):
    relationships: list[RelationshipRow]
    total: int
    limit: int
    offset: int
    unknown_spaces: list[str] = Field(default_factory=list, description=_UNKNOWN_SPACES)


class GraphNode(BaseModel):
    id: str
    name: str
    type: str
    mention_count: int


class GraphEdge(BaseModel):
    source: str
    target: str
    type: str
    weight: int


class GraphVisualization(BaseModel):
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    node_count: int
    edge_count: int
    truncated: bool
    unknown_spaces: list[str] = Field(default_factory=list, description=_UNKNOWN_SPACES)


# ---------------------------------------------------------------------------
# Chat (RAG over memory + local LLM)
# ---------------------------------------------------------------------------


class ChatMessage(BaseModel):
    role: str = Field(..., pattern=r"^(user|assistant)$")
    # 32 KB cap per turn — generous for real conversations, blocks pathological
    # input that would otherwise eat the LLM context budget before retrieval.
    content: str = Field(..., min_length=1, max_length=CHAT_TURN_MAX_LENGTH)

    @field_validator("content", mode="before")
    @classmethod
    def _lone_surrogates_are_spaces(cls, value):
        return _cleaned(value, CHAT_TURN_MAX_LENGTH)


class ChatRequest(_KnownFieldsOnly):
    # Same 8 KB question cap as /api/search — chat re-runs hybrid search
    # against this string before calling the LLM.
    question: str = Field(..., min_length=1, max_length=CHAT_QUESTION_MAX_LENGTH)
    history: list[ChatMessage] = Field(default_factory=list)
    spaces: list[str] | None = None
    limit: int = Field(default=10, ge=1, le=20)
    llm_url: str = Field(default="http://localhost:1234")
    model: str | None = None
    llm_api_key: str | None = Field(default=None, max_length=LLM_API_KEY_MAX_LENGTH)

    _check_spaces = field_validator("spaces", mode="before")(_space_list)

    @field_validator("question", mode="before")
    @classmethod
    def _lone_surrogates_are_spaces(cls, value):
        return _cleaned(value, CHAT_QUESTION_MAX_LENGTH)

    # The model's name is sent back in the answer, and all three go to the model
    # server: half a character can be neither.
    @field_validator("model", "llm_url", "llm_api_key", mode="before")
    @classmethod
    def _whole_characters(cls, value, info):
        # A key over the length limit is refused for its length, without being read.
        if (
            info.field_name == "llm_api_key"
            and isinstance(value, str)
            and len(value) > LLM_API_KEY_MAX_LENGTH
        ):
            return value
        _refuse(input_checks.half_a_character(info.field_name, value))
        return value

    @field_validator("llm_url", mode="before")
    @classmethod
    def _usable(cls, value):
        _refuse(input_checks.unusable_address("llm_url", value))
        return value

    @field_validator("llm_api_key")
    @classmethod
    def _sendable(cls, value):
        _refuse(input_checks.unsendable_key("llm_api_key", value))
        return value


class ChatSource(BaseModel):
    chunk_id: str
    content: str
    similarity: float
    space: str
    speaker: str | None = None
    source: str | None = None
    created_at: datetime | None = None


class ChatResponse(BaseModel):
    answer: str
    sources: list[ChatSource]
    model: str
    query_time_ms: int
    llm_time_ms: int
    status: str = "ok"
    message: str | None = None
    unknown_spaces: list[str] = Field(default_factory=list, description=_UNKNOWN_SPACES)

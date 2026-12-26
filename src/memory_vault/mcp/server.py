"""
MCP server for Memory Vault.

Exposes memory search, storage, and management to Claude Desktop and Claude Code
via the Model Context Protocol (stdio transport).

Tools:
    recall          — search memory with hybrid search (vector + full-text + RRF)
    remember        — store a new memory
    forget          — soft-delete a memory chunk
    purge_forgotten — count forgotten memories a purge would delete (deletes nothing)
    move_memory     — move a memory into another space
    list_memories   — list the memories in a space, with short previews
    memory_status   — system health + statistics

Resources:
    memory://spaces — list of memory spaces
    memory://stats  — current memory statistics
"""

from __future__ import annotations

import asyncio
import contextvars
import decimal
import hashlib
import json
import logging
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

# Load .env from project root
load_dotenv(Path(__file__).parents[2] / ".env")

# Ensure project root is on sys.path for imports
_project_root = str(Path(__file__).parents[2])
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from memory_vault import __version__, input_checks  # noqa: E402
from memory_vault.config import QUERY_MAX_LENGTH  # noqa: E402
from memory_vault.models.db import (  # noqa: E402
    execute_query,
    execute_returning,
    fetch_all,
    fetch_one,
    health_check,
    init_pool,
)
from memory_vault.services.chunks import list_chunk_rows, parse_metadata  # noqa: E402
from memory_vault.services.embedding import MODEL_NAME, embed  # noqa: E402
from memory_vault.services.ingestion import _run_extraction  # noqa: E402
from memory_vault.services.maintenance import (  # noqa: E402
    DEFAULT_PURGE_AGE_DAYS,
    count_matching_forgotten,
)
from memory_vault.services.search import (  # noqa: E402
    hybrid_search,
    log_query,
    parse_since,
    resolve_space_names,
)
from memory_vault.services.spaces import (  # noqa: E402
    ChunkNotFound,
    DuplicateInSpace,
    SpaceNotFound,
    move_chunk,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("mcp.memory-vault")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _json_default(obj):
    """Handle Decimal and datetime in JSON serialization."""
    if isinstance(obj, decimal.Decimal):
        return float(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _dumps(obj, **kw):
    return json.dumps(obj, default=_json_default, **kw)


def _estimate_tokens(text: str) -> int:
    return len(text) // 4


_TRUNCATION_SUFFIX = "... [truncated]"


def _truncate_to_tokens(text: str, max_tokens: int) -> str:
    """Cut `text` so that it plus its truncation marker fits in `max_tokens`.

    `_estimate_tokens` is `len(text) // 4`, so a token allowance converts to
    four times as many characters. The marker is part of what gets sent, so it
    comes out of the same allowance rather than being added on top — otherwise
    truncating to the limit still exceeds it.
    """
    if max_tokens <= 0:
        return _TRUNCATION_SUFFIX
    allowed_chars = max_tokens * 4 - len(_TRUNCATION_SUFFIX)
    if allowed_chars <= 0:
        return _TRUNCATION_SUFFIX
    if len(text) <= allowed_chars:
        return text
    return text[:allowed_chars] + _TRUNCATION_SUFFIX


def _budget_results(results: list[dict], max_tokens: int) -> tuple[list[dict], bool]:
    """
    Fit results within a token budget.
    Top results get full content (up to 60% budget), rest get truncated.
    """
    if not results:
        return results, False

    budgeted = []
    tokens_used = 0
    full_budget = int(max_tokens * 0.6)
    truncated = False

    for r in results:
        content = r["content"]
        entry_tokens = _estimate_tokens(content) + 40

        if tokens_used < full_budget and tokens_used + entry_tokens > max_tokens:
            # Room by the full-content rule, but this one entry would blow the
            # whole budget on its own. The first result always satisfies
            # `tokens_used < full_budget`, so without this a single oversized
            # memory was admitted whole and the advertised cap meant nothing.
            truncated = True
            r_copy = dict(r)
            r_copy["content"] = _truncate_to_tokens(content, max_tokens - tokens_used - 40)
            budgeted.append(r_copy)
            tokens_used += _estimate_tokens(r_copy["content"]) + 40
        elif tokens_used < full_budget:
            budgeted.append(r)
            tokens_used += entry_tokens
        elif tokens_used < max_tokens:
            truncated = True
            r_copy = dict(r)
            if len(content) > 200:
                r_copy["content"] = content[:200] + "... [truncated]"
            budgeted.append(r_copy)
            tokens_used += _estimate_tokens(r_copy["content"]) + 40
        else:
            truncated = True
            break

    return budgeted, truncated


async def _unknown_space_fields(unknown: list[str]) -> dict:
    """What an answer adds when a space that was asked for does not exist.

    The lists are cut short, with a count of the rest, so that a long list
    cannot flood the agent's context. Nothing is added when all are known.
    """
    if not unknown:
        return {}
    rows = await fetch_all("SELECT name FROM memory_spaces ORDER BY name")
    available = [r["name"] for r in rows]
    shown = input_checks.MCP_NAMES_SHOWN
    return {
        "unknown_spaces": input_checks.shown_names(unknown[:shown]),
        "unknown_spaces_more": max(len(unknown) - shown, 0),
        "available_spaces": available[:shown],
        "available_spaces_more": max(len(available) - shown, 0),
    }


# ---------------------------------------------------------------------------
# MCP server instance
# ---------------------------------------------------------------------------

# The one tool that still ignores an argument it does not declare: it only reads
# and takes none, so nothing can be misread, and some clients send a dummy one.
_LENIENT_TOOL = "memory_status"

# Last sentence of the error. These two tools name their space argument differently.
_ARGUMENT_HINTS: dict[str, str] = {
    "recall": "To filter by memory space use `spaces`, a list of names.",
    "list_memories": "To list one memory space use `space`, a single name.",
}


# `list_memories`' space when it reads as JSON `null`, as the caller sent it. Some
# SDK versions that we allow hand the tool no value for it, which means every space.
_SPACE_AS_SENT: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "space_as_sent", default=None
)


def _reads_as_null(value: object) -> bool:
    """Whether `value` is a text that the SDK may turn into no value at all."""
    if not isinstance(value, str):
        return False
    try:
        return json.loads(value) is None
    except (ValueError, RecursionError):
        return False


class _MemoryVaultServer(MCPServer):
    """MCPServer whose tools refuse an argument they do not declare.

    The SDK ignores extra arguments, so `recall(space=...)` would search every
    space, and `remember(spaces=...)` would store into `default`, without a
    word. Done in `call_tool`, a public method every transport goes through, so
    the SDK itself stays as it is. What a tool declares is read from the tool,
    so one added later is covered without being listed anywhere.
    """

    async def call_tool(self, name, arguments, context=None):  # type: ignore[override]
        declared = {tool.name: tool.input_schema for tool in await self.list_tools()}
        if name in declared and name != _LENIENT_TOOL:
            allowed = set(declared[name].get("properties", {}))
            unknown = sorted(str(k) for k in arguments if k not in allowed)
            if unknown:
                # Names only: the values the caller sent are not repeated.
                message = (
                    f"Error executing tool {name}: unknown argument(s): "
                    f"{', '.join(repr(k[:40]) for k in unknown[:5])}. "
                    f"Accepted arguments: {', '.join(sorted(allowed)) or 'none'}."
                )
                if name in _ARGUMENT_HINTS:
                    message += f" {_ARGUMENT_HINTS[name]}"
                raise ToolError(message)
        # Checked here, before the SDK reads a text as JSON: the text "null"
        # must never mean every space.
        if name == "recall" and _reads_as_null(arguments.get("spaces")):
            raise ToolError(
                f"Error executing tool {name}: spaces must be a list of names. "
                "Leave it out to use every space."
            )
        if name == "list_memories" and _reads_as_null(arguments.get("space")):
            sent = _SPACE_AS_SENT.set(arguments["space"])
            try:
                return await super().call_tool(name, arguments, context)
            finally:
                _SPACE_AS_SENT.reset(sent)
        return await super().call_tool(name, arguments, context)


# The version is passed explicitly because `MCPServer` defaults it to an empty
# string, and an unset version is what a client shows in its server list — so
# every release so far has introduced itself as "memory-vault" with no version
# at all. Read from the package rather than written here, so it cannot drift
# from the four places a release already updates.
mcp = _MemoryVaultServer("memory-vault", version=__version__)

# ---------------------------------------------------------------------------
# DB lifecycle
# ---------------------------------------------------------------------------

_db_ready = False


async def _ensure_db() -> bool:
    """Initialize the database pool if not already done."""
    global _db_ready
    if not _db_ready:
        try:
            await init_pool(min_size=1, max_size=5)
            _db_ready = True
        except Exception as e:
            logger.error("Failed to connect to database: %s", e)
            return False
    return True


# ---------------------------------------------------------------------------
# Tool: recall
# ---------------------------------------------------------------------------


@mcp.tool()
async def recall(
    query: str,
    spaces: list[str] | None = None,
    since: str | None = None,
    limit: int = 10,
    max_tokens: int = 2000,
    ef_search: int | None = None,
) -> str:
    """
    Search your memories for information relevant to a query.

    Returns chunks ranked by relevance using hybrid search (vector + full-text + RRF).
    Uses query enrichment (keyword extraction + variation) for better recall.
    Results are budgeted to fit within max_tokens to avoid flooding context.

    Args:
        query: The search query — a question, topic, or keyword phrase (up to 8,000
                characters).
        spaces: Filter to specific memory spaces (e.g. ["default", "projects"]).
                If omitted, searches all spaces. An empty list or name is
                refused. A name that no space has is no error: the known ones
                are searched, and the answer lists it in `unknown_spaces`,
                next to `available_spaces`.
        since: Only return memories after this date (ISO format, e.g. "2025-01-01").
        limit: Maximum number of results (default 10, max 50).
        max_tokens: Token budget for results (default 2000).
        ef_search: How much of the vector index to search, 1-1000. Omit to use
                the default (40). Raise it when a search should have found
                something and did not — better recall, slower query. Worth
                trying before concluding a memory is missing.
    """
    if len(query) > QUERY_MAX_LENGTH:
        return _dumps(
            {
                "status": "error",
                "results": [],
                "message": (
                    f"Query is too long: {len(query):,} characters. "
                    f"The limit is {QUERY_MAX_LENGTH:,} characters."
                ),
            }
        )

    problem = input_checks.space_filter("spaces", spaces) or input_checks.half_a_character(
        "since", since
    )
    if problem:
        return _dumps({"status": "error", "results": [], "message": problem})

    if not await _ensure_db():
        return _dumps(
            {
                "status": "offline",
                "results": [],
                "message": "Database is not available.",
            }
        )

    try:
        space_ids: list[int] | None = None
        unknown: list[str] = []
        if spaces is not None:
            space_ids, unknown = await resolve_space_names(spaces)

        since_dt = None
        if since:
            try:
                since_dt = parse_since(since)
            except ValueError:
                return _dumps(
                    {"error": f"Invalid date format: {since}. Use ISO format (YYYY-MM-DD)."}
                )

        limit = min(max(limit, 1), 50)
        max_tokens = min(max(max_tokens, 200), 8000)

        results, variations, elapsed_ms = await hybrid_search(
            query_text=query,
            space_ids=space_ids,
            since=since_dt,
            limit=limit,
            ef_search=ef_search,
        )

        # Observability: memory_status reads queries_24h from query_log,
        # which nothing on the MCP path fed until now.
        await log_query(query, space_ids or None, results, elapsed_ms)

        formatted = []
        for r in results:
            entry = {
                "chunk_id": r.chunk_id,
                "content": r.content,
                "similarity": r.similarity,
                "space": r.space,
                "speaker": r.speaker,
                "source": r.source,
                "created_at": str(r.created_at) if r.created_at else None,
            }
            if r.metadata.get("heading"):
                entry["section_heading"] = r.metadata["heading"]
            formatted.append(entry)

        budgeted, was_truncated = _budget_results(formatted, max_tokens)

        response = {
            "status": "ok",
            "results": budgeted,
            "total_results": len(results),
            "results_shown": len(budgeted),
            "query_time_ms": elapsed_ms,
            "query_variations": variations,
            **await _unknown_space_fields(unknown),
        }
        if was_truncated:
            response["note"] = (
                f"Some results were truncated to fit within {max_tokens} token budget. "
                "Use max_tokens to increase."
            )

        return _dumps(response, indent=2)

    except Exception as e:
        logger.exception("recall failed")
        return _dumps({"status": "error", "results": [], "message": f"Search failed: {e}"})


# ---------------------------------------------------------------------------
# Tool: remember
# ---------------------------------------------------------------------------


@mcp.tool()
async def remember(
    text: str,
    space: str = "default",
    source: str = "mcp",
    speaker: str = "human",
) -> str:
    """
    Store a new memory in the system.

    The text is embedded and stored as a searchable chunk.
    Use this to save important information, decisions, or knowledge.

    Args:
        text: The text content to remember.
        space: Which memory space to store it in (default "default").
        source: Where this memory comes from (default "mcp").
        speaker: Who said/wrote this — "human" or "assistant" (default "human").
    """
    if not await _ensure_db():
        return _dumps({"stored": False, "error": "Database offline"})

    # Boundary validation — mirrors IngestTextRequest.text on the REST surface
    # (min_length=1, max_length=1_000_000). Without these checks the MCP surface
    # silently accepts empty or unbounded payloads that REST rejects with 422.
    if not text:
        return _dumps({"stored": False, "error": "text must not be empty."})
    if len(text) > 1_000_000:
        return _dumps({"stored": False, "error": "text exceeds the 1,000,000 character limit."})
    given = {"text": text, "space": space, "source": source, "speaker": speaker}
    for field, value in given.items():
        problem = input_checks.unstorable(field, value)
        if problem:
            return _dumps({"stored": False, "error": problem})
    if not text.strip():
        return _dumps({"stored": False, "error": input_checks.TEXT_ONLY_WHITE_SPACE})

    try:
        space_row = await fetch_one("SELECT id FROM memory_spaces WHERE name = %s", (space,))
        if not space_row:
            available = await fetch_all("SELECT name FROM memory_spaces ORDER BY name")
            names = [r["name"] for r in available]
            return _dumps(
                {"stored": False, "error": f"Unknown space '{space}'. Available: {names}"}
            )

        space_id = space_row["id"]

        # Embed
        embedding = await asyncio.to_thread(embed, text)
        content_hash = hashlib.sha256(text.encode()).hexdigest()

        # Classify
        category, importance = _classify_memory(text)
        meta = json.dumps({"category": category, "source": source, "content_hash": content_hash})

        chunk_id = str(uuid.uuid4())

        # Insert and detect the duplicate in one statement. A separate
        # SELECT-then-INSERT left a window where two concurrent calls both saw
        # no duplicate and both stored the memory (#111); the unique index from
        # migration 004 plus ON CONFLICT closes it. RETURNING yields no row when
        # the conflict fires, which is how the duplicate case is recognised.
        inserted = await execute_returning(
            """INSERT INTO chunks
                   (id, space_id, chunk_index, speaker, content, embedding,
                    source, importance, metadata)
               VALUES (%s, %s, 0, %s, %s, %s::vector, %s, %s, %s::jsonb)
               ON CONFLICT (space_id, (metadata->>'content_hash'))
                   WHERE metadata->>'content_hash' IS NOT NULL
                     AND metadata->>'source_file' IS NULL
                   DO NOTHING
               RETURNING id""",
            (chunk_id, space_id, speaker, text, str(embedding), f"mcp:{source}", importance, meta),
        )

        if inserted is None:
            # The row already existed, or a concurrent call won the race. Either
            # way the caller gets the same answer as before: the existing chunk.
            existing = await fetch_one(
                """SELECT id FROM chunks
                   WHERE space_id = %s
                     AND metadata->>'content_hash' = %s""",
                (space_id, content_hash),
            )
            return _dumps(
                {
                    "stored": False,
                    "duplicate": True,
                    "existing_chunk_id": str(existing["id"]) if existing else None,
                    "message": "This memory already exists (exact duplicate).",
                }
            )

        # Best-effort graph extraction — mirrors REST/file ingestion. The
        # helper swallows extraction errors so the chunk stays committed;
        # skipping it here silently orphaned MCP-stored memories from the
        # knowledge graph, which is what #100 reported.
        await _run_extraction(chunk_id, text, space_id)

        return _dumps(
            {
                "stored": True,
                "chunk_id": chunk_id,
                "space": space,
                "category": category,
                "importance": importance,
                "message": "Memory stored successfully.",
            }
        )

    except Exception as e:
        logger.exception("remember failed")
        return _dumps({"stored": False, "error": str(e)})


def _classify_memory(text: str) -> tuple[str, float]:
    """Classify a memory into a category and assign importance."""
    t = text.lower()

    if any(
        w in t
        for w in (
            "decided",
            "decision",
            "agreed",
            "chose",
            "will use",
            "going with",
            "picked",
            "committed to",
            "locked",
        )
    ):
        return "decision", 0.8

    if any(
        w in t
        for w in (
            "learned",
            "lesson",
            "mistake",
            "insight",
            "realized",
            "discovered",
            "takeaway",
            "never again",
        )
    ):
        return "lesson", 0.75

    if any(
        w in t
        for w in (
            "prefer",
            "always use",
            "convention",
            "never use",
            "style",
            "rule",
            "must",
            "non-negotiable",
        )
    ):
        return "preference", 0.7

    if any(
        w in t
        for w in (
            "pattern",
            "approach",
            "technique",
            "architecture",
            "strategy",
            "workflow",
            "pipeline",
            "design",
        )
    ):
        return "pattern", 0.7

    return "fact", 0.5


# ---------------------------------------------------------------------------
# Tool: forget
# ---------------------------------------------------------------------------


@mcp.tool()
async def forget(chunk_id: str) -> str:
    """
    Soft-delete a memory chunk by ID.

    The chunk is removed from search results but stays in the database until a
    person purges it. There is no command to restore a forgotten memory today.
    Sets importance to 0 and marks it in metadata.

    Args:
        chunk_id: The UUID of the chunk to forget.
    """
    if not await _ensure_db():
        return _dumps({"success": False, "error": "Database offline"})

    try:
        row = await fetch_one(
            "SELECT id, content, metadata FROM chunks WHERE id = %s",
            (chunk_id,),
        )
        if not row:
            return _dumps({"success": False, "error": f"Chunk {chunk_id} not found."})

        meta = row["metadata"] or {}
        if isinstance(meta, str):
            meta = json.loads(meta)

        if meta.get("forgotten"):
            return _dumps({"success": False, "error": f"Chunk {chunk_id} is already forgotten."})

        meta["forgotten"] = True
        meta["forgotten_at"] = datetime.now(UTC).isoformat()

        await execute_query(
            """UPDATE chunks
               SET importance = 0,
                   metadata = %s::jsonb,
                   updated_at = now()
               WHERE id = %s""",
            (json.dumps(meta), chunk_id),
        )

        preview = row["content"][:80] + "..." if len(row["content"]) > 80 else row["content"]
        return _dumps(
            {
                "success": True,
                "chunk_id": chunk_id,
                "message": f'Memory forgotten: "{preview}"',
            }
        )

    except Exception as e:
        logger.exception("forget failed")
        return _dumps({"success": False, "error": str(e)})


# ---------------------------------------------------------------------------
# Tool: purge_forgotten
# ---------------------------------------------------------------------------


# Annotations for the tool below. The MCP specification treats a tool with none
# as possibly destructive, and this one deletes nothing. The HTTP transport
# registers the tools a second time and carries these over.
PURGE_FORGOTTEN_ANNOTATIONS = ToolAnnotations(readOnlyHint=True, destructiveHint=False)


@mcp.tool(annotations=PURGE_FORGOTTEN_ANNOTATIONS)
async def purge_forgotten(older_than_days: int = DEFAULT_PURGE_AGE_DAYS) -> str:
    """
    Count the forgotten memories a purge would delete. This tool deletes nothing.

    `forget` is a soft delete: the memory stops appearing in search but the row
    stays. Nothing removes it afterwards unless a person runs the purge. This
    tool does not run it. It returns how many forgotten memories are at least
    `older_than_days` old, and the command that deletes them for good.

    Do not run that command yourself. Show it to the user and let them decide.
    Deleting is permanent, and there is no command to restore a forgotten
    memory today. The count does not show which memories match, and a value
    below 7 includes memories forgotten in the last week.

    Args:
        older_than_days: Count only memories forgotten at least this many days
            ago. The default is 30. Pass 0 to count every forgotten memory.
    """
    if not await _ensure_db():
        return _dumps({"success": False, "error": "Database offline"})

    if older_than_days < 0:
        return _dumps({"success": False, "error": "older_than_days cannot be negative."})

    try:
        matching = await count_matching_forgotten(older_than_days)
        command = f"memory-vault purge-forgotten --older-than {older_than_days}"

        return _dumps(
            {
                "success": True,
                "deleted": 0,
                "matching": matching,
                "older_than_days": older_than_days,
                "command": command,
                "message": (
                    f"Nothing was deleted. {matching} forgotten memory(ies) are at least "
                    f"{older_than_days} day(s) old. Running `{command}` deletes them for good. "
                    "Do not run this command yourself. Show it to the user and let them "
                    "decide. The count does not show which memories match, and a value "
                    "below 7 includes memories forgotten in the last week."
                ),
            }
        )

    except Exception as e:
        logger.exception("purge_forgotten failed")
        return _dumps({"success": False, "error": str(e)})


@mcp.tool()
async def move_memory(chunk_id: str, target_space: str) -> str:
    """
    Move a stored memory into a different space.

    The memory keeps its content and embedding; only the space it belongs to
    changes. Its knowledge-graph entries are rebuilt in the target space so
    the graph and search agree about where it lives.

    The target space must already exist — use the dashboard or the API to
    create one first.

    Args:
        chunk_id: The UUID of the chunk to move.
        target_space: Name of the space to move it into.
    """
    problem = input_checks.unstorable("target_space", target_space)
    if problem:
        return _dumps({"success": False, "error": problem})

    if not await _ensure_db():
        return _dumps({"success": False, "error": "Database offline"})

    try:
        result = await move_chunk(chunk_id, target_space)
    except ChunkNotFound:
        return _dumps({"success": False, "error": f"Chunk {chunk_id} not found."})
    except SpaceNotFound:
        available = await fetch_all("SELECT name FROM memory_spaces ORDER BY name")
        names = [r["name"] for r in available]
        return _dumps(
            {
                "success": False,
                "error": f"Unknown space '{target_space}'. Available: {names}",
            }
        )
    except DuplicateInSpace as e:
        return _dumps({"success": False, "error": str(e)})
    except Exception as e:
        logger.exception("move_memory failed")
        return _dumps({"success": False, "error": str(e)})

    if not result["moved"]:
        return _dumps(
            {
                "success": True,
                **result,
                "message": f"Memory is already in '{target_space}'.",
            }
        )

    return _dumps(
        {
            "success": True,
            **result,
            "message": f"Memory moved from '{result['from_space']}' to '{target_space}'.",
        }
    )


# ---------------------------------------------------------------------------
# Tool: list_memories
# ---------------------------------------------------------------------------


# Read-only, for the same reason as PURGE_FORGOTTEN_ANNOTATIONS above.
LIST_MEMORIES_ANNOTATIONS = ToolAnnotations(readOnlyHint=True, destructiveHint=False)


@mcp.tool(annotations=LIST_MEMORIES_ANNOTATIONS)
async def list_memories(
    space: str | None = None,
    limit: int = 50,
    offset: int = 0,
    sort: str = "recent",
    include_forgotten: bool = False,
    preview_chars: int = 200,
) -> str:
    """
    List stored memories, one page at a time, with a short preview of each.

    Use this to browse or audit a space. `recall` ranks by relevance to a
    query, so it cannot list everything a space holds. Nothing is changed.

    If memories are added or forgotten between two pages, `offset` shifts and
    the listing can skip or repeat some. List everything first, then make
    changes.

    Args:
        space: Name of the space to list. Omit to list all spaces. An empty
               value is refused. An unknown name returns no rows, and the answer
               lists it in `unknown_spaces`, next to `available_spaces`.
        limit: Memories per page, 1-200 (default 50).
        offset: How many memories to skip, 0 or more. Pass the previous
                response's next_offset to get the next page.
        sort: "recent" (newest first, the default) or "importance".
        include_forgotten: Also list forgotten memories (hidden by default).
        preview_chars: Characters of each memory to return, 1-1000
                       (default 200). "truncated" says whether it was cut.
    """

    if space is None:
        space = _SPACE_AS_SENT.get()

    def error(message: str) -> str:
        return _dumps({"status": "error", "memories": [], "message": message})

    if not 1 <= limit <= 200:
        return error("limit must be between 1 and 200.")
    if offset < 0:
        return error("offset cannot be negative.")
    if offset > input_checks.MAX_OFFSET:
        return error(f"offset cannot be larger than {input_checks.MAX_OFFSET:,}.")
    if sort not in ("recent", "importance"):
        return error("sort must be 'recent' or 'importance'.")
    if not 1 <= preview_chars <= 1000:
        return error("preview_chars must be between 1 and 1000.")
    problem = input_checks.space_filter("space", space)
    if problem:
        return error(problem)

    if not await _ensure_db():
        return _dumps(
            {"status": "offline", "memories": [], "message": "Database is not available."}
        )

    try:
        unknown: list[str] = []
        if space is not None:
            _ids, unknown = await resolve_space_names([space])

        # An unknown name lists nothing, without looking again: a space created
        # in between must not turn up under a name reported as unknown.
        rows, total = [], 0
        if not unknown:
            rows, total = await list_chunk_rows(
                space=space,
                limit=limit,
                offset=offset,
                sort=sort,
                include_forgotten=include_forgotten,
            )

        memories = [
            {
                "chunk_id": str(r["id"]),
                "space": r["space"],
                "created_at": r["created_at"],
                "importance": float(r["importance"] or 0.0),
                "source": r["source"],
                "forgotten": bool(parse_metadata(r["metadata"]).get("forgotten")),
                "preview": r["content"][:preview_chars],
                "truncated": len(r["content"]) > preview_chars,
            }
            for r in rows
        ]
        returned = len(memories)

        # Counts and parameters only — never memory text or space names.
        logger.info(
            "list_memories: returned %d of %d (limit=%d offset=%d sort=%s include_forgotten=%s)",
            returned,
            total,
            limit,
            offset,
            sort,
            include_forgotten,
        )

        return _dumps(
            {
                "status": "ok",
                "space": space,
                "total": total,
                "limit": limit,
                "offset": offset,
                "returned": returned,
                "next_offset": offset + returned if offset + returned < total else None,
                "memories": memories,
                **await _unknown_space_fields(unknown),
            },
            indent=2,
        )

    except Exception as e:
        # The exception type only: a database error's text can echo parameter
        # values, such as the space name.
        logger.error("list_memories failed: %s", type(e).__name__)
        return error(str(e))


# ---------------------------------------------------------------------------
# Tool: memory_status
# ---------------------------------------------------------------------------


@mcp.tool()
async def memory_status() -> str:
    """
    Get the current status of the memory system.

    Returns database health, chunk counts per space, and embedding model info.
    """
    if not await _ensure_db():
        return _dumps({"status": "offline", "message": "Cannot connect to database."})

    try:
        db_status = await health_check()
        db_ok = db_status["status"] == "healthy"

        rows = await fetch_all("""
            SELECT ms.name,
                   COUNT(c.id) AS total,
                   COUNT(c.id) FILTER (
                       WHERE c.importance > 0
                         AND (c.metadata->>'forgotten')::boolean IS NOT TRUE
                   ) AS active
            FROM memory_spaces ms
            LEFT JOIN chunks c ON c.space_id = ms.id
            GROUP BY ms.name
            ORDER BY ms.name
        """)

        spaces = {}
        total_chunks = 0
        active_chunks = 0
        for r in rows:
            spaces[r["name"]] = {"total": r["total"], "active": r["active"]}
            total_chunks += r["total"]
            active_chunks += r["active"]

        # Recent query stats
        ql = await fetch_one("""
            SELECT COUNT(*) AS cnt, AVG(latency_ms) AS avg_lat
            FROM query_log
            WHERE created_at >= now() - interval '24 hours'
        """)

        return _dumps(
            {
                "status": "online" if db_ok else "degraded",
                "database": "connected" if db_ok else "error",
                "embedding_model": MODEL_NAME,
                "total_chunks": total_chunks,
                "active_chunks": active_chunks,
                # The difference was already derivable, but only by subtracting.
                # Naming it makes accumulation something an operator can see
                # rather than compute — and it is what tells them whether a
                # purge (the CLI command or a schedule) is worth running.
                "forgotten_chunks": total_chunks - active_chunks,
                "chunks_per_space": spaces,
                "queries_24h": ql["cnt"] if ql else 0,
                "avg_latency_ms": round(float(ql["avg_lat"]), 1) if ql and ql["avg_lat"] else None,
            },
            indent=2,
        )

    except Exception as e:
        logger.exception("memory_status failed")
        return _dumps({"status": "error", "message": str(e)})


# ---------------------------------------------------------------------------
# Resource: memory://spaces
# ---------------------------------------------------------------------------


@mcp.resource("memory://spaces")
async def list_spaces() -> str:
    """List all memory spaces with descriptions and chunk counts."""
    if not await _ensure_db():
        return _dumps([])

    rows = await fetch_all("""
        SELECT ms.name, ms.description,
               COUNT(c.id) FILTER (
                   WHERE c.importance > 0
                     AND (c.metadata->>'forgotten')::boolean IS NOT TRUE
               ) AS chunk_count
        FROM memory_spaces ms
        LEFT JOIN chunks c ON c.space_id = ms.id
        GROUP BY ms.id, ms.name, ms.description
        ORDER BY ms.name
    """)

    return _dumps(
        [
            {
                "name": r["name"],
                "description": r["description"],
                "chunk_count": r["chunk_count"],
            }
            for r in rows
        ],
        indent=2,
    )


# ---------------------------------------------------------------------------
# Resource: memory://stats
# ---------------------------------------------------------------------------


@mcp.resource("memory://stats")
async def memory_stats() -> str:
    """Current memory system statistics — chunks, queries, latency."""
    if not await _ensure_db():
        return _dumps({"status": "offline"})

    rows = await fetch_all("""
        SELECT ms.name,
               COUNT(c.id) FILTER (
                   WHERE c.importance > 0
                     AND (c.metadata->>'forgotten')::boolean IS NOT TRUE
               ) AS active
        FROM memory_spaces ms
        LEFT JOIN chunks c ON c.space_id = ms.id
        GROUP BY ms.name ORDER BY ms.name
    """)

    ql = await fetch_one("""
        SELECT COUNT(*) AS cnt, AVG(latency_ms) AS avg_lat,
               COUNT(*) FILTER (WHERE result_count = 0) AS zero_results
        FROM query_log
        WHERE created_at >= now() - interval '24 hours'
    """)

    return _dumps(
        {
            "chunks_per_space": {r["name"]: r["active"] for r in rows},
            "total_active_chunks": sum(r["active"] for r in rows),
            "queries_24h": ql["cnt"] if ql else 0,
            "avg_latency_ms": round(float(ql["avg_lat"]), 1) if ql and ql["avg_lat"] else None,
            "zero_result_queries_24h": ql["zero_results"] if ql else 0,
        },
        indent=2,
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main():
    mcp.run()


if __name__ == "__main__":
    main()

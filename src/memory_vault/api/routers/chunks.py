"""Chunk management — list, fetch, soft-delete."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from memory_vault.api.deps import require_token
from memory_vault.api.schemas import (
    ChunkList,
    ChunkMoveRequest,
    ChunkMoveResponse,
    ChunkSummary,
    ForgetResponse,
)
from memory_vault.models.db import execute_query, fetch_all, fetch_one
from memory_vault.services.spaces import ChunkNotFound, DuplicateInSpace, SpaceNotFound, move_chunk

router = APIRouter(prefix="/api", tags=["chunks"], dependencies=[Depends(require_token)])


def _row_to_summary(row: dict) -> ChunkSummary:
    meta = row.get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (json.JSONDecodeError, TypeError):
            meta = {}
    return ChunkSummary(
        chunk_id=str(row["id"]),
        content=row["content"],
        space=row["space"],
        source=row.get("source"),
        speaker=row.get("speaker"),
        importance=float(row.get("importance") or 0.0),
        created_at=row.get("created_at"),
        metadata=meta,
    )


@router.get("/chunks", response_model=ChunkList)
async def list_chunks(
    space: str | None = Query(default=None, description="Filter by space name"),
    entity_id: UUID | None = Query(
        default=None,
        description="Only chunks that mention this knowledge-graph entity.",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    sort: str = Query(default="recent", pattern="^(recent|importance)$"),
    include_forgotten: bool = Query(default=False),
) -> ChunkList:
    """List chunks with pagination. Defaults to newest first, active only."""
    where: list[str] = []
    params: list = []

    if not include_forgotten:
        where.append("(c.metadata->>'forgotten')::boolean IS NOT TRUE")

    if space:
        where.append("ms.name = %s")
        params.append(space)

    if entity_id is not None:
        # EXISTS rather than a join. Since #110 an entity gets one mention row
        # per occurrence, so a chunk naming it three times joins to three rows
        # — the same chunk three times in the list and a count inflated past
        # the number of chunks that exist. EXISTS asks the question actually
        # being asked ("is it mentioned here at all") and stops at the first
        # hit, so no DISTINCT is needed and the row shape is unchanged.
        #
        # `entity_mentions` directly, not the `live_entity_mentions` view: the
        # view hardcodes `forgotten IS NOT TRUE`, which would quietly override
        # `include_forgotten=true` for entity-filtered queries only. Forgotten
        # chunks stay hidden by default through the clause above, so the two
        # parameters keep agreeing.
        where.append(
            "EXISTS (SELECT 1 FROM entity_mentions em "
            "WHERE em.chunk_id = c.id AND em.entity_id = %s)"
        )
        params.append(entity_id)

    where_sql = "WHERE " + " AND ".join(where) if where else ""
    # `id` last: a file import inserts all its parts in one transaction, so they
    # share one timestamp, and without a tie-breaker the database may order
    # them differently for each page, repeating some memories and skipping others.
    order_sql = (
        "ORDER BY c.created_at DESC, c.id DESC"
        if sort == "recent"
        else "ORDER BY c.importance DESC, c.created_at DESC, c.id DESC"
    )

    # nosec B608 — `where_sql` is composed from a closed list of literal
    # template strings ("ms.name = %s", etc.); user values flow through %s
    # parameters in `params`. No user-controlled SQL fragments.
    total_row = await fetch_one(
        f"""SELECT COUNT(*) AS n
            FROM chunks c JOIN memory_spaces ms ON ms.id = c.space_id
            {where_sql}""",  # nosec B608
        tuple(params) if params else None,
    )
    total = int(total_row["n"]) if total_row else 0

    # nosec B608 — same as above; `order_sql` is also drawn from a closed
    # set of literal templates picked by the validated `sort` enum.
    rows = await fetch_all(
        f"""SELECT c.id, c.content, c.source, c.speaker, c.importance,
                   c.created_at, c.metadata, ms.name AS space
            FROM chunks c JOIN memory_spaces ms ON ms.id = c.space_id
            {where_sql}
            {order_sql}
            LIMIT %s OFFSET %s""",  # nosec B608
        tuple([*params, limit, offset]),
    )

    return ChunkList(
        chunks=[_row_to_summary(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/chunks/{chunk_id}", response_model=ChunkSummary)
async def get_chunk(chunk_id: UUID) -> ChunkSummary:
    row = await fetch_one(
        """SELECT c.id, c.content, c.source, c.speaker, c.importance,
                  c.created_at, c.metadata, ms.name AS space
           FROM chunks c JOIN memory_spaces ms ON ms.id = c.space_id
           WHERE c.id = %s""",
        (chunk_id,),
    )
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chunk not found")
    return _row_to_summary(row)


@router.delete("/chunks/{chunk_id}", response_model=ForgetResponse)
async def forget_chunk(chunk_id: UUID) -> ForgetResponse:
    """Soft-delete a chunk (same behavior as the MCP `forget` tool)."""
    row = await fetch_one(
        "SELECT id, content, metadata FROM chunks WHERE id = %s",
        (chunk_id,),
    )
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chunk not found")

    meta = row["metadata"] or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (json.JSONDecodeError, TypeError):
            meta = {}

    if meta.get("forgotten"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Chunk is already forgotten",
        )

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

    preview = row["content"][:80] + ("..." if len(row["content"]) > 80 else "")
    return ForgetResponse(
        success=True,
        # The path value is a UUID object now that FastAPI validates it. The
        # response has always carried a string, and changing that would alter
        # the API for every existing client.
        chunk_id=str(chunk_id),
        message=f'Memory forgotten: "{preview}"',
    )


@router.post("/chunks/{chunk_id}/move", response_model=ChunkMoveResponse)
async def move_chunk_endpoint(chunk_id: UUID, req: ChunkMoveRequest) -> ChunkMoveResponse:
    """Move a chunk into another existing space.

    The content and embedding are untouched; the chunk's knowledge-graph
    entries are rebuilt in the target space so the graph and search agree
    about where the memory lives.
    """
    try:
        # move_chunk takes the id as a string; FastAPI has already proved the
        # path value is a well-formed UUID by this point.
        result = await move_chunk(str(chunk_id), req.target_space)
    except ChunkNotFound as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except SpaceNotFound as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except DuplicateInSpace as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e

    message = (
        f"Memory moved from '{result['from_space']}' to '{result['to_space']}'."
        if result["moved"]
        else f"Memory is already in '{result['to_space']}'."
    )
    return ChunkMoveResponse(success=True, message=message, **result)

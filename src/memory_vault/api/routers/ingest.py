"""Ingestion endpoints — quick text + file upload."""

from __future__ import annotations

import contextlib
import logging
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status

from memory_vault import input_checks
from memory_vault.adapters.base import FileRefused
from memory_vault.api.deps import require_token
from memory_vault.api.schemas import (
    IngestFileResult,
    IngestFilesResponse,
    IngestResponse,
    IngestTextRequest,
)
from memory_vault.models.db import database_unreachable
from memory_vault.services.ingestion import (
    IngestionJob,
    IngestionPipeline,
    note,
    store_text,
    with_note,
)
from memory_vault.services.spaces import InvalidSpaceName, ensure_space

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["ingest"], dependencies=[Depends(require_token)])

# 25 MB cap on uploads — generous for personal-memory ingestion (a single
# markdown export, conversation log, or transcript), small enough to keep
# tempfile + pipeline memory bounded.
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
_UPLOAD_CHUNK = 1024 * 1024  # 1 MB streaming reads

# Batch limits. The per-file cap is the single-upload cap, unchanged — one
# file should not become more permissive by arriving with company. The
# aggregate cap is what stops fifty files of 24 MB each, and the file-count
# cap stops ten thousand tiny ones, which is a different way to spend the
# same afternoon.
MAX_BATCH_FILES = 100
MAX_BATCH_BYTES = 100 * 1024 * 1024

# What a file is rejected for before anything is read. Kept as a message the
# caller can act on, rather than the underlying exception.
_EMPTY_FILE = "File is empty."
_ONLY_WHITE_SPACE = "File contains only white space."
_NOTHING_TO_STORE = "File contains nothing to store."
_NOT_INGESTED = "Could not be ingested."
_UNAVAILABLE = "Database temporarily unavailable."
_TOO_LARGE = f"File exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB per-file limit."
_BATCH_FULL = f"Skipped: the batch reached its {MAX_BATCH_BYTES // (1024 * 1024)} MB total limit."


def _reject_bad_filename(filename: str) -> str | None:
    """Return why `filename` is unusable, or None if it is fine.

    Same rule as the single-file upload: the on-disk path is a tempfile we
    control, so there is no real escape, but the name is echoed back and
    stored as the chunk's source, and "../../etc/passwd" should not turn up
    in the dashboard.
    """
    if not filename:
        return "Missing filename."
    problem = input_checks.unstorable("file name", filename)
    if problem:
        return problem
    if ".." in filename or "/" in filename or "\\" in filename or filename.startswith("."):
        return "Invalid filename. Path separators and traversal patterns are not allowed."
    return None


def _reason(job: IngestionJob, filename: str) -> str:
    """Why a job failed, naming the file as the caller did."""
    if isinstance(job.error, OSError):
        # A general reason; the log has the details.
        return _NOT_INGESTED
    return str(job.error).replace(job.file_path, filename) or _NOT_INGESTED


def _file_result(job: IngestionJob, filename: str) -> IngestFileResult:
    error = None
    if job.error is not None:
        error = _UNAVAILABLE if database_unreachable(job.error) else _reason(job, filename)
    elif job.only_white_space:
        error = _ONLY_WHITE_SPACE
    elif job.nothing_to_store:
        error = _NOTHING_TO_STORE
    return IngestFileResult(
        filename=filename,
        stored=error is None and job.chunks_created > 0,
        chunks_created=job.chunks_created,
        error=error,
        note=job.note,
    )


def _batch_message(results: list[IngestFileResult], chunks_created: int) -> str:
    stored = sum(1 for r in results if r.stored)
    unchanged = [r.filename for r in results if not r.stored and r.error is None]
    failed = sum(1 for r in results if r.error is not None)
    message = f"Ingested {chunks_created} chunks from {stored} file{'' if stored == 1 else 's'}"
    if unchanged:
        message += f"; unchanged: {', '.join(unchanged)}"
    if failed:
        message += f"; {failed} failed"
    return message


def _not_storable(refusal: Exception) -> HTTPException:
    """A text or file that cannot be stored as it is. Sending it again will not help."""
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(refusal))


def _refused(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


async def _one_value_per_field(request: Request) -> None:
    """Refuse `space` or `file` sent more than once, and a `space` that is not text.

    The route would take the last value, or the default for an empty file part,
    without a word. A dependency, so that it answers before the parameters are
    checked.
    """
    form = await request.form()
    spaces = form.getlist("space")
    if len(spaces) > 1:
        raise _refused("Send `space` only once.")
    if spaces and not isinstance(spaces[0], str):
        raise _refused("Space name must be text, not a file.")
    if len(form.getlist("file")) > 1:
        raise _refused(
            "Send `file` only once. To upload several, send them as `files` to /api/ingest/files."
        )


async def _check_upload_fields(request: Request, known: tuple[str, ...], space: str) -> None:
    """Refuse what the route's parameters cannot tell apart from a good request.

    FastAPI ignores a form field it was not asked for, so `spaces` instead of
    `space` would store into `default`, and it counts an empty field as a
    missing one. Both are read from the parsed form. Field names are repeated,
    cut short, and values never.
    """
    form = await request.form()
    unknown = sorted(name for name in form if name not in known)
    if unknown:
        named = ", ".join(repr(name[:40]) for name in unknown[:5])
        raise _refused(f"Unknown form field(s): {named}. Accepted fields: {', '.join(known)}.")
    if form.get("space") == "":
        raise _refused("Space name must not be empty.")
    problem = input_checks.unstorable("space", space)
    if problem:
        raise _refused(problem)


async def _resolve_space_id(name: str) -> int:
    """Return the space's id, creating it on first write.

    Ingesting into a space that does not exist yet used to 404, which meant a
    caller had to create the space in a separate request before its first
    write. The name still has to be one the API would accept from an explicit
    create, so a typo cannot quietly produce a junk space with any spelling.
    """
    try:
        return await ensure_space(name)
    except InvalidSpaceName as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e


@router.post("/ingest/text", response_model=IngestResponse)
async def ingest_text_endpoint(req: IngestTextRequest) -> IngestResponse:
    """Ingest a single text string as one chunk."""
    await _resolve_space_id(req.space)
    try:
        chunk_id, partial = await store_text(
            text=req.text,
            space=req.space,
            source=req.source,
            speaker=req.speaker,
        )
    except FileRefused as e:
        raise _not_storable(e) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e

    return IngestResponse(
        stored=True,
        chunk_id=chunk_id,
        chunks_created=1,
        message=with_note("Text stored successfully.", note(partial=partial)),
    )


@router.post(
    "/ingest/file", response_model=IngestResponse, dependencies=[Depends(_one_value_per_field)]
)
async def ingest_file_endpoint(
    request: Request,
    file: UploadFile = File(...),
    space: str = Form(default="default"),
) -> IngestResponse:
    """
    Upload a file and run it through the full ingestion pipeline.

    Adapter is auto-detected from filename/content (markdown, plaintext, Claude JSON).
    """
    await _check_upload_fields(request, ("file", "space"), space)

    filename = file.filename or "upload.txt"
    problem = input_checks.unstorable("file name", filename)
    if problem:
        raise _refused(problem)

    # Reject path-traversal patterns and absolute/multi-segment paths in the
    # uploaded filename. The actual on-disk path is a tempfile we control, so
    # there's no real escape — but the filename is echoed in the response and
    # stored in the chunk's source metadata, so we do not want "../../etc/passwd"
    # surfacing in the dashboard or exports.
    if ".." in filename or "/" in filename or "\\" in filename or filename.startswith("."):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid filename. Path separators and traversal patterns are not allowed.",
        )

    suffix = Path(filename).suffix or ".txt"

    # Stream the upload to a tempfile while enforcing the size cap. Reading
    # the whole upload into memory first would let a malicious or accidental
    # 1GB upload exhaust the process before we can reject it.
    bytes_written = 0
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = tmp.name
            while True:
                chunk = await file.read(_UPLOAD_CHUNK)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        detail=(
                            f"File too large. Maximum upload size is "
                            f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
                        ),
                    )
                tmp.write(chunk)

        if bytes_written == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded file is empty.",
            )

        # Only now: a refused upload must not leave a new space behind.
        space_id = await _resolve_space_id(space)

        try:
            pipeline = IngestionPipeline(max_workers=1)
            # Read from the tempfile, but record the name the user uploaded.
            # The tempfile is deleted when this request ends, so persisting its
            # path left every uploaded chunk pointing at something gone.
            job = pipeline.enqueue(tmp_path, space_id, source_name=filename)
            stats = await pipeline.run_all()
        except HTTPException:
            raise
        except Exception as exc:
            # Don't leak the underlying exception message to the client —
            # it can include filesystem paths from temp upload handling.
            # The log names the kind of error (LOG_LEVEL=DEBUG adds the
            # traceback); X-Request-ID lets users correlate.
            logger.exception("Ingestion pipeline crashed")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Ingestion failed. Check server logs.",
            ) from exc

        if job.error is not None and database_unreachable(job.error):
            # The same 503 as for every other request.
            raise job.error

        if isinstance(job.error, FileRefused):
            raise _not_storable(job.error)

        if stats.failed:
            # Adapter-level failure (bad file content, unsupported format) is
            # the user's bad input, not a server fault — return 400.
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Could not ingest {filename}: {_reason(job, filename)}",
            )

        return IngestResponse(
            stored=stats.chunks_created > 0,
            chunks_created=stats.chunks_created,
            message=with_note(f"Ingested {stats.chunks_created} chunks from {filename}", job.note),
        )

    finally:
        if tmp_path:
            Path(tmp_path).unlink(missing_ok=True)


async def _spool_upload(
    file: UploadFile, remaining_budget: int
) -> tuple[str | None, int, str | None]:
    """Stream one upload to a tempfile.

    Returns (temp path, bytes written, rejection reason). Exactly one of the
    path or the reason is set. Streamed rather than read whole so a large
    upload is rejected while it arrives instead of after it has been held in
    memory — and in a batch that matters more, since several could arrive at
    once.
    """
    filename = file.filename or ""
    suffix = Path(filename).suffix or ".txt"

    written = 0
    tmp_path: str | None = None
    rejection: str | None = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = tmp.name
            while True:
                blob = await file.read(_UPLOAD_CHUNK)
                if not blob:
                    break
                written += len(blob)
                if written > MAX_UPLOAD_BYTES:
                    rejection = _TOO_LARGE
                    break
                if written > remaining_budget:
                    rejection = _BATCH_FULL
                    break
                tmp.write(blob)
        # Removed only once it is closed: Windows refuses to delete an open file.
        if rejection:
            Path(tmp_path).unlink(missing_ok=True)
            return None, 0, rejection
    except OSError:
        if tmp_path:
            Path(tmp_path).unlink(missing_ok=True)
        logger.exception("Failed to spool an upload")
        return None, 0, "Could not read the uploaded file."
    except BaseException:
        # BaseException because CancelledError is not an Exception. The caller
        # never gets this path, so nothing else would remove the file. A failed
        # delete must not replace what is being raised.
        if tmp_path:
            with contextlib.suppress(OSError):
                Path(tmp_path).unlink(missing_ok=True)
        raise

    if written == 0:
        Path(tmp_path).unlink(missing_ok=True)
        return None, 0, _EMPTY_FILE

    return tmp_path, written, None


@router.post(
    "/ingest/files",
    response_model=IngestFilesResponse,
    dependencies=[Depends(_one_value_per_field)],
)
async def ingest_files_endpoint(
    request: Request,
    files: list[UploadFile] = File(...),
    space: str = Form(default="default"),
) -> IngestFilesResponse:
    """Upload several files in one request.

    Answers per file rather than as a single verdict. One malformed file in a
    batch of thirty should not discard the other twenty-nine, and the caller
    needs to know which one to fix — so the response lists every file with its
    own outcome, and the request succeeds as long as it was well-formed.

    A batch is bounded three ways: per file (the same cap a lone upload gets),
    in aggregate, and by file count. Any one of them alone leaves an easy way
    to spend all the disk and time available.
    """
    await _check_upload_fields(request, ("files", "space"), space)

    if len(files) > MAX_BATCH_FILES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Too many files. Maximum is {MAX_BATCH_FILES} per request.",
        )

    # One place per file, in upload order.
    results: list[IngestFileResult | None] = [None] * len(files)
    # (place in the upload, tempfile, the name the user uploaded)
    spooled: list[tuple[int, str, str]] = []
    budget = MAX_BATCH_BYTES

    try:
        for place, upload in enumerate(files):
            filename = upload.filename or ""

            reason = _reject_bad_filename(filename)
            if reason:
                results[place] = IngestFileResult(
                    filename=filename or "(unnamed)", stored=False, error=reason
                )
                continue

            tmp_path, written, reason = await _spool_upload(upload, budget)
            if reason:
                results[place] = IngestFileResult(filename=filename, stored=False, error=reason)
                continue

            assert tmp_path is not None  # nosec B101 — guaranteed when reason is None
            budget -= written
            spooled.append((place, tmp_path, filename))

        chunks_created = 0

        if spooled:
            # Only now: a batch with no usable file must not leave a new space behind.
            space_id = await _resolve_space_id(space)
            pipeline = IngestionPipeline(max_workers=1)
            # source_name is what the chunk records. Without it every chunk
            # would point at a tempfile that is deleted before the response is
            # sent — the same defect as a single upload, one per file instead
            # of one per request.
            jobs = [
                (place, filename, pipeline.enqueue(tmp_path, space_id, source_name=filename))
                for place, tmp_path, filename in spooled
            ]

            try:
                stats = await pipeline.run_all()
            except Exception as exc:
                logger.exception("Batch ingestion crashed for %d files", len(spooled))
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Ingestion failed. Check server logs.",
                ) from exc

            chunks_created = stats.chunks_created
            for place, filename, job in jobs:
                results[place] = _file_result(job, filename)

        answered = [r for r in results if r is not None]
        return IngestFilesResponse(
            files=answered,
            files_succeeded=sum(1 for r in answered if r.stored),
            files_unchanged=sum(1 for r in answered if not r.stored and r.error is None),
            files_failed=sum(1 for r in answered if r.error is not None),
            chunks_created=chunks_created,
            message=_batch_message(answered, chunks_created),
        )

    finally:
        for _, tmp_path, _ in spooled:
            Path(tmp_path).unlink(missing_ok=True)

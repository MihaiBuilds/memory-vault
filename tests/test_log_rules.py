"""
What may reach the log at the default level.

A fault is one line with the kind of error and its place, without the error's
text and without a traceback, whichever library wrote it. Errors at start and
while connecting keep their words, with secrets hidden. `LOG_LEVEL=DEBUG` keeps
the tracebacks.
"""

from __future__ import annotations

import asyncio
import gc
import io
import json
import logging
import logging.config
import os
import subprocess
import sys

import psycopg
import pytest
import structlog
from httpx import ASGITransport, AsyncClient
from uvicorn.config import LOGGING_CONFIG

from memory_vault.api.app import create_app
from memory_vault.api.request_guard import RequestGuard
from memory_vault.logging_config import configure_logging, install_record_rules

MARKER = "CANARY-words-of-a-user"
PASSWORD = "hunter2-made-up"


@pytest.fixture(autouse=True)
def _default_level(monkeypatch):
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    install_record_rules()


class _Lines(logging.Handler):
    """Each record as a handler writes it, a traceback included."""

    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(logging.Formatter("%(message)s"))
        self.lines: list[tuple[str, int, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append((record.name, record.levelno, self.format(record)))

    @property
    def text(self) -> str:
        return "\n".join(line for _, _, line in self.lines)

    def of(self, name: str) -> list[str]:
        return [line for logger, _, line in self.lines if logger == name]

    def faults(self) -> list[str]:
        return [line for _, level, line in self.lines if level >= logging.ERROR]


@pytest.fixture
def lines(monkeypatch):
    # An earlier set-up of uvicorn's logging keeps its lines from the root.
    monkeypatch.setattr(logging.getLogger("uvicorn"), "propagate", True)
    handler = _Lines()
    logging.getLogger().addHandler(handler)
    yield handler
    logging.getLogger().removeHandler(handler)


def _raise(message: str = MARKER) -> None:
    raise RuntimeError(message)


def _logged(name: str, write) -> None:
    try:
        _raise()
    except RuntimeError as error:
        write(logging.getLogger(name), error)


# ---------------------------------------------------------------------------
# The record rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["memory_vault.somewhere", "a_library.inside", "mcp.shared.x"])
def test_a_traceback_becomes_the_kind_of_error(lines, name):
    _logged(name, lambda log, _: log.exception("It broke"))

    [line] = lines.of(name)
    assert line == "It broke: RuntimeError"


def test_the_place_in_our_code_is_named(lines):
    from memory_vault.services.spaces import validate_space_name

    try:
        validate_space_name(MARKER + "\n")
    except ValueError:
        logging.getLogger("a_library").warning("Refused", exc_info=True)

    [line] = lines.of("a_library")
    assert line.startswith("Refused: InvalidSpaceName at services/spaces.py:")
    assert MARKER not in line


def test_an_error_given_as_an_argument_is_not_written_out(lines):
    _logged("a_library", lambda log, error: log.warning("Failed for %s: %s", "a job", error))
    _logged("a_library", lambda log, error: log.error(error))

    assert lines.of("a_library") == ["Failed for a job: RuntimeError", "RuntimeError"]


@pytest.mark.parametrize("name", ["psycopg.pool", "psycopg", "uvicorn.error"])
def test_a_connection_error_keeps_its_words_with_secrets_hidden(lines, name):
    error = OSError(f"connection refused\n  password={PASSWORD}")

    logging.getLogger(name).warning("error connecting: %s", error)

    [line] = lines.of(name)
    assert "connection refused" in line
    assert PASSWORD not in line
    assert "\n" not in line


def test_log_level_debug_keeps_the_traceback(lines, monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "debug")

    _logged("a_library", lambda log, _: log.exception("It broke"))

    [line] = lines.of("a_library")
    assert "Traceback" in line and MARKER in line


def test_a_logger_set_to_debug_keeps_the_traceback(lines, caplog):
    caplog.set_level(logging.DEBUG, logger="a_debugged_library")

    _logged("a_debugged_library", lambda log, _: log.exception("It broke"))

    assert "Traceback" in lines.text


@pytest.mark.parametrize("kind", ["Task", "Future"])
async def test_an_exception_nobody_retrieved_is_named_by_its_kind(lines, kind):
    async def _fail():
        raise ValueError(MARKER)

    if kind == "Task":
        left = asyncio.create_task(_fail())
    else:
        left = asyncio.get_running_loop().create_future()
        left.set_exception(ValueError(MARKER))
    await asyncio.sleep(0)
    del left
    gc.collect()

    assert lines.of("asyncio") == [f"{kind} exception was never retrieved: ValueError"]


async def test_a_line_of_asyncio_without_an_error_keeps_its_first_line(lines):
    asyncio.get_running_loop().call_exception_handler(
        {"message": "Something was left open", "what": MARKER}
    )

    assert lines.of("asyncio") == ["Something was left open"]


async def test_a_callback_that_fails_is_logged_without_its_arguments(lines):
    def _fail(text):
        raise ValueError(text)

    asyncio.get_running_loop().call_soon(_fail, MARKER)
    await asyncio.sleep(0)

    assert lines.of("asyncio") == ["Exception in callback: ValueError"]


def test_the_access_log_has_no_query_string(lines):
    access = logging.getLogger("an.access.test")
    record = logging.getLogRecordFactory()(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1", "GET", f"/api/chunks?space={MARKER}", "1.1", 200),
        None,
    )
    access.handle(record)

    assert record.getMessage() == '127.0.0.1:1 - "GET /api/chunks HTTP/1.1" 200'


_START_TRACEBACK = f"""Traceback (most recent call last):
  File "/x/starlette/routing.py", line 683, in lifespan
    async with self.lifespan_context(app) as maybe_state:
               ^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "/x/memory_vault/models/db.py", line 1, in init_pool
    raise RuntimeError(words)
RuntimeError: EMBEDDING_DIMENSIONS=1 does not match
password={PASSWORD}
"""


def test_a_failed_start_keeps_its_words_without_the_traceback(lines):
    logging.getLogger("uvicorn.error").error(_START_TRACEBACK)

    [line] = lines.of("uvicorn.error")
    assert "RuntimeError: EMBEDDING_DIMENSIONS=1 does not match" in line
    assert "Traceback" not in line and "routing.py" not in line
    assert PASSWORD not in line and "\n" not in line


def test_a_failed_start_keeps_its_traceback_with_debug(lines, monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")

    logging.getLogger("uvicorn.error").error(_START_TRACEBACK)

    assert lines.of("uvicorn.error") == [_START_TRACEBACK]


def test_a_warning_of_the_mcp_sdk_is_cut(lines):
    logging.getLogger("mcp.server.stdio").warning(
        "Rejected malformed request (id %r): %s", 1, "x" * 2000
    )

    [line] = lines.of("mcp.server.stdio")
    assert line.startswith("Rejected malformed request (id 1): xxx")
    assert len(line) == 256


def test_a_line_that_cannot_be_prepared_is_neither_lost_nor_raised(lines):
    _logged("a_library", lambda log, _: log.exception("%d of them", MARKER))

    [line] = lines.of("a_library")
    assert line.startswith("A log line from a_library could not be prepared (line ")
    assert MARKER not in line


def test_setting_up_twice_and_uvicorns_own_set_up_keep_the_rules():
    install_record_rules()
    factory = logging.getLogRecordFactory()
    install_record_rules()
    configure_logging()
    assert logging.getLogRecordFactory() is factory

    logging.config.dictConfig(LOGGING_CONFIG)
    written = io.StringIO()
    [handler] = logging.getLogger("uvicorn").handlers
    before = handler.setStream(written)
    try:
        _logged("uvicorn.error", lambda log, e: log.error("Exception in ASGI\n", exc_info=e))
    finally:
        handler.setStream(before)

    assert written.getvalue().strip().endswith("Exception in ASGI: RuntimeError")
    assert MARKER not in written.getvalue()


def test_structlog_loggers_follow_the_rules_too():
    configure_logging()
    written = io.StringIO()
    handler = logging.getLogger().handlers[0]
    before = handler.setStream(written)
    try:
        try:
            _raise()
        except RuntimeError:
            structlog.get_logger("later.code").exception("It broke")
    finally:
        handler.setStream(before)

    assert '"event": "It broke: RuntimeError"' in written.getvalue()
    assert MARKER not in written.getvalue()


@pytest.mark.parametrize("level", ["DEBUG", "WARNING"])
def test_the_module_start_of_mcp_reads_log_level(tmp_path, level):
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "import logging, memory_vault.mcp.server; "
            "print(logging.getLevelName(logging.getLogger().level))",
        ],
        env={**os.environ, "LOG_LEVEL": level},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=90,
        check=True,
    )
    assert done.stdout.strip() == level


@pytest.mark.parametrize(
    "env,words",
    [
        ({"EMBEDDING_DIMENSIONS": "1"}, "EMBEDDING_DIMENSIONS=1 does not match"),
        ({"DB_PASSWORD": PASSWORD}, "password authentication failed"),
    ],
    ids=["dimensions", "password"],
)
def test_a_server_started_by_itself_says_why_it_cannot_start(tmp_path, env, words):
    log_file = tmp_path / "app.jsonl"
    done = subprocess.run(
        [sys.executable, "-m", "memory_vault.api.server"],
        env={**os.environ, "LOG_FILE": str(log_file), "API_PORT": "0", **env},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    everything = done.stdout + done.stderr + log_file.read_text(encoding="utf-8")

    assert done.returncode != 0
    assert words in everything
    assert "Traceback" not in everything
    assert PASSWORD not in everything


# ---------------------------------------------------------------------------
# One line for each fault
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/early", "/late"])
async def test_a_fault_in_a_request_is_one_line(lines, path):
    from fastapi.responses import StreamingResponse

    app = create_app()

    async def _early():
        _raise()

    async def _late():
        async def _body():
            yield b"begun"
            _raise()

        return StreamingResponse(_body())

    app.add_api_route("/early", _early)
    app.add_api_route("/late", _late)
    # Before the page that answers every other path.
    app.router.routes.insert(0, app.router.routes.pop())
    app.router.routes.insert(0, app.router.routes.pop())
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await client.get(path)

    [line] = lines.faults()
    # The place is the last line of ours that the error went through.
    assert line.startswith("Unhandled error in request: RuntimeError at ")
    assert MARKER not in lines.text


def test_the_server_does_not_write_a_logged_fault_again(lines):
    from memory_vault.logging_config import mark_logged

    try:
        _raise()
    except RuntimeError as error:
        mark_logged(error)
        logging.getLogger("uvicorn.error").error("Exception in ASGI application\n", exc_info=error)

    assert lines.lines == []


# ---------------------------------------------------------------------------
# What we write ourselves
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("route", ["/api/ingest/file", "/api/ingest/files"])
async def test_an_upload_that_fails_names_no_file(client, auth_headers, lines, monkeypatch, route):
    from memory_vault.services import ingestion

    def _broken(_texts):
        _raise()

    monkeypatch.setattr(ingestion, "embed_batch", _broken)
    field = "file" if route.endswith("file") else "files"

    await client.post(
        route,
        headers={**auth_headers, "X-Request-ID": "mine-7"},
        files=[(field, (f"{MARKER}.{MARKER}.md", b"Ada wrote notes.", "text/markdown"))],
    )

    assert any("RuntimeError at services/ingestion.py:" in x for x in lines.faults())
    assert MARKER not in lines.text


@pytest.mark.parametrize("route", ["/api/ingest/file", "/api/ingest/files"])
async def test_an_upload_of_white_space_names_no_file(client, auth_headers, lines, route):
    field = "file" if route.endswith("file") else "files"

    await client.post(
        route,
        headers=auth_headers,
        files=[(field, (f"{MARKER}.md", b"  \n  ", "text/markdown"))],
    )

    assert any("Skipping an empty upload" in line for _, _, line in lines.lines)
    assert MARKER not in lines.text


async def test_an_upload_that_cannot_be_kept_names_no_file(
    client, auth_headers, lines, monkeypatch
):
    from memory_vault.api.routers import ingest

    def _full(*_args, **_kwargs):
        raise OSError(28, MARKER)

    monkeypatch.setattr(ingest.tempfile, "NamedTemporaryFile", _full)

    await client.post(
        "/api/ingest/files",
        headers=auth_headers,
        files=[("files", (f"{MARKER}.md", b"Ada", "text/markdown"))],
    )

    assert any("OSError (ENOSPC) at api/routers/ingest.py:" in x for x in lines.faults())
    assert MARKER not in lines.text


async def test_a_file_on_the_command_line_is_still_named(tmp_path, lines):
    from memory_vault.services.ingestion import IngestionPipeline
    from memory_vault.services.spaces import ensure_space

    path = tmp_path / "blank.md"
    path.write_text("  ")
    pipeline = IngestionPipeline(max_workers=1)
    pipeline.enqueue(str(path), await ensure_space("default"))
    await pipeline.run_all()

    assert f"Skipping empty file: {path}" in lines.text


async def test_space_and_entity_names_are_not_logged(client, auth_headers, lines):
    from memory_vault.models.db import execute_query, execute_returning
    from memory_vault.services.spaces import ensure_space

    name = "errors-name-not-for-the-log"
    await execute_query("DELETE FROM memory_spaces WHERE name = %s", (name,), commit=True)
    space_id = await ensure_space(name)
    ids = []
    for entity in ("Canary Alpha", "Canary Beta"):
        row = await execute_returning(
            "INSERT INTO entities (space_id, name, type) VALUES (%s, %s, 'PERSON') RETURNING id",
            (space_id, entity),
        )
        ids.append(str(row["id"]))

    r = await client.post(
        "/api/graph/entities/merge",
        headers=auth_headers,
        json={"winner_id": ids[0], "loser_id": ids[1]},
    )
    assert r.status_code == 200, r.text
    r = await client.delete(f"/api/spaces/{name}", headers=auth_headers)
    assert r.status_code in (200, 204), r.text

    [merged] = lines.of("memory_vault.services.graph")
    created, deleted = lines.of("memory_vault.services.spaces")
    assert merged.startswith(f"Merged entity {ids[1]} into {ids[0]}:")
    assert created == f"Created space on first write: id {space_id}"
    assert deleted == f"Space deleted: id {space_id}"
    assert name not in merged and "Canary" not in merged


async def test_mcp_over_http_that_cannot_start_says_why(lines, monkeypatch):
    from memory_vault.mcp import http_transport

    def _broken():
        _raise(f"no route password={PASSWORD}")

    monkeypatch.setenv("MCP_HTTP_ENABLED", "true")
    monkeypatch.setattr(http_transport, "build_mcp_http_app", _broken)

    assert http_transport.mount_mcp_http(None) is False

    [line] = lines.of("memory_vault.mcp.http_transport")
    assert "RuntimeError: no route" in line
    assert PASSWORD not in line and "Traceback" not in line


def test_a_spacy_model_that_cannot_load_says_why(lines, monkeypatch):
    import spacy

    from memory_vault.extraction import spacy_extractor

    def _damaged(_name):
        raise ValueError(f"damaged model password={PASSWORD}")

    monkeypatch.setattr(spacy, "load", _damaged)
    monkeypatch.setattr(spacy_extractor, "_load_attempted", False)
    monkeypatch.setattr(spacy_extractor, "_nlp", None)

    spacy_extractor._get_nlp()

    [line] = lines.of("memory_vault.extraction.spacy_extractor")
    assert "ValueError: damaged model" in line
    assert PASSWORD not in line and "Traceback" not in line


async def test_a_failed_health_check_says_why_without_secrets(lines, monkeypatch):
    from memory_vault.models import db

    class _Pool:
        def connection(self, **_kwargs):
            raise OSError(f"connection refused password={PASSWORD}")

    async def _pool():
        return _Pool()

    monkeypatch.setattr(db, "get_pool", _pool)

    await db.health_check()

    [line] = lines.of("memory_vault.models.db")
    assert "connection refused" in line
    assert PASSWORD not in line


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
async def test_a_failed_token_lookup(lines, monkeypatch, level):
    monkeypatch.setenv("LOG_LEVEL", level)
    logger = logging.getLogger("memory_vault.api.request_guard")
    before = logger.level
    logger.setLevel(level)
    sent = []

    async def send(message):
        sent.append(message)

    guard = RequestGuard(None, requests_per_minute=60)
    try:
        raise psycopg.OperationalError(MARKER)
    except psycopg.OperationalError as error:
        await guard._lookup_failed(send, error)
    finally:
        logger.setLevel(before)

    assert sent[0]["status"] == 503
    (line,) = lines.of(logger.name)
    if level == "DEBUG":
        assert line.startswith(f"Token lookup could not reach the database: {MARKER}")
        assert "Traceback (most recent call last)" in line
    else:
        assert line == "Token lookup could not reach the database: OperationalError"


# ---------------------------------------------------------------------------
# An embedding model that cannot be loaded
# ---------------------------------------------------------------------------

_LOAD_A_MODEL = """
from memory_vault.logging_config import configure_logging
from memory_vault.services.embedding import embed

configure_logging()
try:
    embed("hello")
except Exception as e:
    print(f"{type(e).__name__}: {e}")
"""


def _load_a_model(tmp_path, **env) -> tuple[str, list[dict]]:
    """What the caller gets and what is logged, in a process of its own."""
    log_file = tmp_path / "app.jsonl"
    done = subprocess.run(
        [sys.executable, "-c", _LOAD_A_MODEL],
        env={**os.environ, "LOG_LEVEL": "INFO", "LOG_FILE": str(log_file), **env},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=90,
        check=True,
    )
    logged = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert "Traceback" not in done.stderr
    return done.stdout.strip(), [line for line in logged if line["level"] != "info"]


def test_an_unsupported_model_is_named_in_the_log(tmp_path):
    model = tmp_path / "made-up-model"
    model.mkdir()
    (model / "modules.json").write_text(
        json.dumps([{"type": "sentence_transformers.models.Dense", "path": "1_Dense"}]),
        encoding="utf-8",
    )

    raised, lines = _load_a_model(tmp_path, EMBEDDING_MODEL=str(model))

    words = (
        f"EMBEDDING_MODEL {str(model)!r} is not supported: "
        "it uses modules this service does not run: ['Dense']."
    )
    assert raised == f"UnsupportedEmbeddingModelError: {words}"
    [line] = lines
    assert line["level"] == "error"
    assert line["event"] == (
        f"Failed to load embedding model {model}: UnsupportedEmbeddingModelError: {words}"
    )


def test_a_failed_download_is_named_in_the_log(tmp_path):
    # Offline with an empty cache: the real download code fails without a request.
    raised, lines = _load_a_model(
        tmp_path,
        EMBEDDING_MODEL="made-up-org/made-up-model",
        HF_HOME=str(tmp_path / "hf"),
        HF_HUB_OFFLINE="1",
    )

    words = "Could not download EMBEDDING_MODEL 'made-up-org/made-up-model' (made-up-org/made-up-model): "
    assert raised.startswith(f"RuntimeError: {words}")
    [line] = lines
    assert line["level"] == "error"
    assert line["event"] == (
        "Failed to load embedding model made-up-org/made-up-model: " + " ".join(raised.split())
    )


def test_the_api_is_started_without_websockets(monkeypatch):
    from memory_vault.api import server

    started = {}
    monkeypatch.setattr(server.uvicorn, "run", lambda *args, **kwargs: started.update(kwargs))

    server.main()

    assert started["ws"] == "none"


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_the_api_keeps_uvicorn_from_making_its_own_loop_on_windows(monkeypatch, platform):
    """psycopg can't use the Proactor loop, which uvicorn would make on Windows."""
    from memory_vault.api import server

    started = {}
    monkeypatch.setattr(server.uvicorn, "run", lambda *args, **kwargs: started.update(kwargs))
    monkeypatch.setattr(sys, "platform", platform)

    server.main()

    assert started["ws"] == "none"
    if platform == "win32":
        assert started.get("loop") == "none"
        config = server.uvicorn.Config(server.app, loop=started["loop"], log_config=None)
        assert config.get_loop_factory() is None
    else:
        assert started.get("loop", "auto") == "auto"

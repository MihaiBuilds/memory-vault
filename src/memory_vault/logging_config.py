"""
Structured JSON logging for Memory Vault.

Single configure_logging() call wires up:
  - structlog with JSON renderer
  - stdlib logging captured into the same pipeline (so FastAPI / psycopg / etc.
    end up as JSON too, not text)
  - request-ID contextvar that auto-binds to every log record emitted during
    a given HTTP request (FastAPI middleware lives in src/api/middleware.py)
  - rotating file handler at LOG_FILE (default: /var/log/memory-vault/app.jsonl
    in Docker, ./logs/app.jsonl elsewhere)

Privacy rule: log identifiers (chunk_id, space_id, request_id, user_id),
never user-supplied content. `install_record_rules` applies it to errors in
every line of the process: without `LOG_LEVEL=DEBUG` an error is named by its
kind and place, never by its text or traceback. The diagnose CLI also runs a
redaction sweep over the file at bundle time as a safety net.
"""

from __future__ import annotations

import errno
import logging
import logging.handlers
import os
import sys
import traceback
from collections.abc import Mapping
from contextvars import ContextVar
from pathlib import Path

import structlog

from memory_vault.redaction import redact_secrets

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)


def _add_request_id(_, __, event_dict: dict) -> dict:
    rid = request_id_var.get()
    if rid is not None:
        event_dict["request_id"] = rid
    return event_dict


_PACKAGE = Path(__file__).parent
# Code that runs what another part of ours asks for, so never the place of a fault.
_HELPERS = frozenset({_PACKAGE / "models" / "db.py", _PACKAGE / "services" / "turns.py"})


def describe_error(error: BaseException) -> str:
    """What kind of fault `error` is and where in our code, without its text.

    For example `UndefinedTable (SQLSTATE 42P01) at services/chunks.py:77`. An
    error's own text can quote what a caller sent. The place is the last one in
    our code outside the helpers for database queries and for work in turns.
    """
    described = type(error).__name__
    status = getattr(getattr(error, "response", None), "status_code", None)
    if sqlstate := getattr(error, "sqlstate", None):
        described += f" (SQLSTATE {sqlstate})"
    elif isinstance(status, int):
        described += f" (HTTP {status})"
    elif isinstance(error, OSError) and error.errno in errno.errorcode:
        described += f" ({errno.errorcode[error.errno]})"

    ours = [
        (Path(frame.filename), frame.lineno)
        for frame in traceback.extract_tb(error.__traceback__)
        if Path(frame.filename).is_relative_to(_PACKAGE)
    ]
    if ours:
        outside = [place for place in ours if place[0] not in _HELPERS]
        path, line = (outside or ours)[-1]
        described += f" at {path.relative_to(_PACKAGE).as_posix()}:{line}"
    return described


def error_words(error: BaseException | str) -> str:
    """The words of an error at start or while connecting, on one line.

    They come from the operator's settings and the database server, and the
    operator needs them. Secrets are hidden.
    """
    if isinstance(error, BaseException):
        error = f"{type(error).__name__}: {error}"
    return " ".join(redact_secrets(error[:2000]).split())


def log_level() -> int:
    return getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO)


def mark_logged(error: BaseException) -> None:
    """Note that `error` has its line, so the server does not write a second one."""
    error._mv_logged = True  # type: ignore[attr-defined]


def is_logged(error: BaseException | None) -> bool:
    return getattr(error, "_mv_logged", False)


def _debugging(logger_name: str) -> bool:
    # The variable as well as the logger: uvicorn's loggers stay at INFO.
    return log_level() <= logging.DEBUG or logging.getLogger(logger_name).isEnabledFor(
        logging.DEBUG
    )


# Libraries whose errors are about starting and connecting, so their words stay.
_CONNECTION_LOGGERS = ("uvicorn", "psycopg")
# The MCP SDK's own warnings can quote a header or a request; they are cut.
_SDK_LOGGERS = ("mcp.server", "mcp.shared", "sse_starlette")
_SDK_LINE_LIMIT = 256


def _words_of_traceback(text: str) -> str:
    """The error's own words from a traceback that was passed on as text.

    Starlette sends a failed start to uvicorn this way. The words are what
    follows the last frame and its source lines.
    """
    lines = text.rstrip().splitlines()
    frames = [n for n, line in enumerate(lines) if line.lstrip(" |").startswith('File "')]
    rest = lines[frames[-1] + 1 :] if frames else lines[-1:]
    while len(rest) > 1 and rest[0].startswith((" ", "\t")):
        rest = rest[1:]
    return error_words("\n".join(rest))


def _apply_record_rules(record: logging.LogRecord) -> None:
    if record.name == "uvicorn.access":
        # The query string is what a caller searched or filtered for.
        client, method, path, *others = record.args  # type: ignore[misc]
        record.args = (client, method, path.split("?", 1)[0], *others)

    error = record.exc_info[1] if record.exc_info else None
    if is_logged(error):
        record.mv_repeat = True
    if _debugging(record.name):
        return

    keep_words = record.name.startswith(_CONNECTION_LOGGERS)

    def safe(value: object) -> object:
        if not isinstance(value, BaseException):
            return value
        return error_words(value) if keep_words else describe_error(value)

    record.msg = safe(record.msg)
    if isinstance(record.args, Mapping):
        record.args = {key: safe(value) for key, value in record.args.items()}
    elif record.args:
        record.args = tuple(safe(value) for value in record.args)

    if (
        record.name.startswith("uvicorn")
        and isinstance(record.msg, str)
        and record.msg.lstrip(" +|").startswith(("Traceback (", "Exception Group Traceback ("))
    ):
        record.msg, record.args = _words_of_traceback(record.getMessage()), ()

    if record.name.startswith(_SDK_LOGGERS) and record.levelno >= logging.WARNING:
        record.msg, record.args = record.getMessage()[:_SDK_LINE_LIMIT], ()

    if record.name == "asyncio":
        # After the first line it writes out objects, such as a task with its error's text.
        record.msg, record.args = record.getMessage().partition("\n")[0], ()
        # A failed callback's first line holds its arguments.
        if record.msg.startswith("Exception in callback"):
            record.msg = "Exception in callback"

    if record.exc_info:
        if error is not None:
            record.msg = f"{record.getMessage().rstrip()}: {describe_error(error)}"
            record.args = ()
        record.exc_info = record.exc_text = None


def install_record_rules() -> None:
    """Apply the rules above to every log record, whichever handler writes it.

    Done where records are made, so it also covers libraries, later code and
    the handlers that uvicorn and `logging.basicConfig` add. Safe to call more
    than once.
    """
    previous = logging.getLogRecordFactory()
    if getattr(previous, "applies_record_rules", False):
        return

    def factory(*args, **kwargs) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        try:
            _apply_record_rules(record)
        except Exception:
            # Neither lose the line nor write out what could not be checked.
            record.msg = "A log line from %s could not be prepared (line %s)"
            record.args = (record.name, record.lineno)
            record.exc_info = record.exc_text = None
        return record

    factory.applies_record_rules = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)
    logging.getLogger("uvicorn.error").addFilter(
        lambda record: not getattr(record, "mv_repeat", False)
    )


def _structlog_exception(logger, method_name: str, event_dict: dict) -> dict:
    """`format_exc_info`, under the same rule as the records above."""
    info = event_dict.get("exc_info")
    # A record from `logging` has been through the rules already.
    if info and "_record" not in event_dict and not _debugging(logger.name):
        if isinstance(info, BaseException):
            error = info
        else:
            error = info[1] if isinstance(info, tuple) else sys.exc_info()[1]
        del event_dict["exc_info"]
        if error is not None:
            event_dict["event"] = f"{event_dict.get('event')}: {describe_error(error)}"
    return structlog.processors.format_exc_info(logger, method_name, event_dict)


def quiet_mcp_sdk() -> None:
    """Keep the MCP SDK's lines about single calls out of the log.

    Below WARNING the SDK writes the text of each failed call, which can hold
    what a caller sent. The server writes a line of its own instead. With
    `LOG_LEVEL=DEBUG` the SDK's lines stay.
    """
    level = log_level()
    if level > logging.DEBUG:
        logging.getLogger("mcp.server").setLevel(max(level, logging.WARNING))


def _resolve_log_file() -> Path:
    explicit = os.environ.get("LOG_FILE")
    if explicit:
        return Path(explicit)
    if Path("/.dockerenv").exists():
        return Path("/var/log/memory-vault/app.jsonl")
    return Path.cwd() / "logs" / "app.jsonl"


def configure_logging() -> None:
    install_record_rules()
    level = log_level()

    log_file = _resolve_log_file()
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
    except (PermissionError, OSError):
        # Read-only filesystem or no write access — fall back to stderr only.
        log_file = None

    shared_processors: list = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        _add_request_id,
        structlog.processors.StackInfoRenderer(),
        _structlog_exception,
    ]

    structlog.configure(
        processors=shared_processors
        + [
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.make_filtering_bound_logger(level),
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(),
        ],
    )

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)

    stderr_handler = logging.StreamHandler(stream=sys.stderr)
    stderr_handler.setFormatter(formatter)
    root.addHandler(stderr_handler)

    # At every level, and before the log file is opened, which can end this
    # function early: their lines hold the addresses that are called, and the
    # model server's address comes from a caller.
    for library in ("httpx", "httpcore"):
        logging.getLogger(library).setLevel(logging.WARNING)

    if log_file is not None:
        try:
            file_handler = logging.handlers.TimedRotatingFileHandler(
                log_file,
                when="midnight",
                backupCount=7,
                encoding="utf-8",
            )
        except OSError:
            # The directory exists but the file cannot be opened — a read-only
            # filesystem with no volume mounted at the log path is the usual
            # cause. The mkdir above succeeds there because the directory is
            # baked into the image, so this is the branch that actually catches
            # it. stderr logging is already attached, and losing the log file is
            # not a reason to refuse to start.
            root.warning(
                "log file %s is not writable; continuing with stderr logging only",
                log_file,
            )
            return
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

    # Quiet noisy third-party loggers at INFO; respect LOG_LEVEL=DEBUG override.
    if level > logging.DEBUG:
        for noisy in ("urllib3", "asyncio"):
            logging.getLogger(noisy).setLevel(logging.WARNING)


def get_log_file() -> Path | None:
    """Used by the diagnose CLI to locate the log file for bundling."""
    candidate = _resolve_log_file()
    return candidate if candidate.exists() else None

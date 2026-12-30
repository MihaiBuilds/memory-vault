"""
`memory-vault diagnose` — bundle everything needed for a bug report into a
single redacted zip the user can attach to a GitHub issue.

Two run modes:
  - In-container: read /var/log/memory-vault/app.jsonl + env + status.
    Skips docker-related collection with a note.
  - On-host:      additionally shells out to `docker compose ps` and
    `docker compose logs db` so the bundle is complete.

Privacy: the redaction sweep over every file is the safety net, not the only line of defence.
The structured-logging discipline (chunk_id only, never chunk content) is the
primary protection — see src/logging_config.py docstring.
"""

from __future__ import annotations

import errno
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from memory_vault.logging_config import get_log_file
from memory_vault.redaction import MV_TOKEN, redact_secrets

APP_LOG_TAIL_LINES = 1000
DB_LOG_TAIL_LINES = 500

_REDACT_ENV_KEYS = {
    "DB_PASSWORD",
    "POSTGRES_PASSWORD",
    "API_TOKEN",
    "MV_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
}

# Substrings that flag a key as sensitive even if not in the explicit allowlist.
_REDACT_KEY_SUBSTRINGS = ("password", "secret", "token", "api_key", "apikey")

_TRACEBACK = "Traceback (most recent call last)"

# Postgres logs a failed CREATE ROLE or ALTER ROLE with the statement text:
# `PASSWORD 'value'`, the value in single or double quotes, a quote inside it
# written twice. Any other way of writing the value (`E'...'`, `U&'...'`,
# `$$...$$`, escaped quotes) or a value cut off before its closing quote hides
# the rest of the line.
_SQL_PASSWORD_RE = re.compile(
    r"""(?ix)(PASSWORD\s+)(?:
        '(?:[^']|'')*'
      | "(?:[^"]|"")*"
      | (?:E' | U&['"] | \$(?:[^\W\d]\w{0,63})?\$ | \\+["'] | ['"]).*$
    )""",
)


def _redact_line(line: str) -> str:
    # The first two rules come first: they keep their own words (`mv_***`).
    line = MV_TOKEN.sub("mv_***", line)
    line = _SQL_PASSWORD_RE.sub(r"\1***", line)
    return redact_secrets(line, marker="***")


def _redact_log_text(text: str) -> str:
    return "\n".join(_redact_line(ln) for ln in text.splitlines())


def _tail(path: Path, n: int) -> str:
    """Read the last n lines of a file. Falls back to whole file for small files."""
    if not path.exists():
        return ""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        # Heuristic: read at most ~1MB from the end and split.
        read_size = min(size, 1_000_000)
        f.seek(size - read_size)
        chunk = f.read().decode("utf-8", errors="replace")
    lines = chunk.splitlines()
    return "\n".join(lines[-n:])


def _home_pattern() -> re.Pattern[str] | None:
    """The home folder however it is written, or None when nothing is to be replaced."""
    home = os.environ.get("USERPROFILE" if os.name == "nt" else "HOME", "").rstrip("/\\")
    # Nothing left for `/`; a bare drive (`C:`) is not a home folder either.
    if not home or home.endswith(":"):
        return None
    # Each folder name as it is and as the JSON log escapes it. Between them
    # `/`, or backslashes, single or doubled. The run is bounded to stay fast.
    parts = [
        f"(?:{re.escape(part)}|{re.escape(json.dumps(part)[1:-1])})"
        for part in re.split(r"[/\\]+", home)
    ]
    # Only whole folder names: with the home `/home/al`, `/home/alice` stays.
    return re.compile(
        r"(?:/|\\{1,16})".join(parts) + r"(?![\w-]|\.\w)",
        re.IGNORECASE if os.name == "nt" else 0,
    )


def _collect_env() -> dict[str, str]:
    """Return env vars relevant to Memory Vault, with sensitive values redacted."""
    relevant_prefixes = ("DB_", "API_", "LOG_", "EMBEDDING_", "SEARCH_", "RRF_", "POSTGRES_")
    out: dict[str, str] = {}
    for key, value in os.environ.items():
        if not key.startswith(relevant_prefixes):
            continue
        lower = key.lower()
        if key in _REDACT_ENV_KEYS or any(s in lower for s in _REDACT_KEY_SUBSTRINGS):
            out[key] = "***"
        else:
            out[key] = value
    return out


def _read_version() -> str:
    # Read from installed package metadata rather than the source tree's
    # pyproject.toml — the src/-layout package doesn't ship pyproject.toml
    # inside the wheel, so the old path-based lookup returned "unknown" on
    # every pip-installed deployment.
    from memory_vault import __version__

    return __version__


def _run(cmd: list[str], timeout: float = 10.0) -> tuple[int, str]:
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        out = result.stdout + ("\n" + result.stderr if result.stderr else "")
        return result.returncode, out
    except FileNotFoundError:
        return -1, f"(command not found: {cmd[0]})"
    except subprocess.TimeoutExpired:
        return -1, f"(command timed out after {timeout}s: {' '.join(cmd)})"
    except OSError as e:
        return -1, f"(command failed: {e})"


def _has_docker() -> bool:
    return shutil.which("docker") is not None


def _in_container() -> bool:
    return Path("/.dockerenv").exists()


def _run_status() -> str:
    """
    Run `memory-vault status` and capture its stdout.

    Uses a subprocess rather than calling `_cmd_status` in-process: the CLI
    function manages its own connection-pool lifecycle (init + close), and
    invoking it from a long-running process (or from inside a test that
    already owns a session-wide pool) would tear that pool down. A subprocess
    gets its own pool and leaves the parent's untouched.
    """
    rc, out = _run(["memory-vault", "status"], timeout=15.0)
    if rc != 0 and not out.strip():
        return f"(status failed: exit code {rc})\n"
    return out


def collect_bundle() -> dict[str, str]:
    """Assemble all sections of the diagnostic bundle as {filename: text}."""
    now = datetime.now(UTC).isoformat()
    sections: dict[str, str] = {}

    # 0. Manifest
    sections["manifest.json"] = json.dumps(
        {
            "memory_vault_version": _read_version(),
            "generated_at_utc": now,
            "in_container": _in_container(),
            "log_tail_lines": APP_LOG_TAIL_LINES,
            "db_log_tail_lines": DB_LOG_TAIL_LINES,
        },
        indent=2,
    )

    # 1. App logs
    log_file = get_log_file()
    if log_file is not None:
        sections["app.jsonl"] = _tail(log_file, APP_LOG_TAIL_LINES)
    else:
        sections["app.jsonl"] = (
            "(no app log file found — set LOG_FILE or ensure logs/app.jsonl exists)\n"
        )

    # 2. status output
    sections["status.txt"] = _run_status()

    # 3. OS / runtime info
    sections["system.txt"] = "\n".join(
        [
            f"platform: {platform.platform()}",
            f"machine: {platform.machine()}",
            f"python: {sys.version.split()[0]}",
            f"executable: {sys.executable}",
            f"cwd: {Path.cwd()}",
            f"in_container: {_in_container()}",
        ]
    )

    # 4. Env (filtered)
    env_lines = [f"{k}={v}" for k, v in sorted(_collect_env().items())]
    sections["env.txt"] = "\n".join(env_lines) if env_lines else "(no relevant env vars set)"

    # 5. Docker info — only if docker is on PATH AND we're not inside the container
    docker_section = []
    if _has_docker() and not _in_container():
        rc1, ps_out = _run(["docker", "compose", "ps"])
        docker_section.append(f"$ docker compose ps  (rc={rc1})\n{ps_out}")
        rc2, db_logs = _run(
            ["docker", "compose", "logs", "--no-color", "--tail", str(DB_LOG_TAIL_LINES), "db"],
            timeout=20.0,
        )
        docker_section.append(
            f"\n$ docker compose logs --tail {DB_LOG_TAIL_LINES} db  (rc={rc2})\n{db_logs}"
        )
    elif _in_container():
        docker_section.append(
            "(skipped — diagnose ran inside the container, no visibility into other "
            "services. Re-run from the host with `memory-vault diagnose` for the "
            "complete bundle.)"
        )
    else:
        docker_section.append("(skipped — `docker` not on PATH)")
    sections["docker.txt"] = "\n".join(docker_section)

    # 6. One sweep over every file: secrets and addresses, then the home folder.
    home = _home_pattern()
    for name, text in sections.items():
        text = _redact_log_text(text)
        sections[name] = home.sub("~", text) if home else text

    return sections


class BundleError(Exception):
    """The bundle can't be written. The message is one line for the user."""


# What a write gets where the folder itself can't be written to.
_NOT_WRITABLE = (errno.EACCES, errno.EPERM, errno.EROFS)


def _try_writing(folder: Path) -> None:
    """Make a file in `folder` and remove it: permission bits don't tell it all."""
    # One try: `tempfile.mkstemp` can try a denied folder so often that it seems to hang.
    probe = folder / f"memory-vault-write-test-{uuid4().hex}"
    with probe.open("x"):
        pass
    probe.unlink()


def _cannot_write(folder: Path, error: Exception) -> BundleError:
    reason = getattr(error, "strerror", None) or str(error)
    return BundleError(f"Can't write the diagnostic bundle to {folder}: {reason}")


def _bundle_folder(out_dir: Path | None) -> Path:
    """The folder for the zip, tried before anything is collected.

    A folder the user named is the only one tried. Without one it is the current
    folder or, where that can't be written to, the log file's folder.
    """
    folder = out_dir
    try:
        if folder is not None:
            folder.mkdir(parents=True, exist_ok=True)
        else:
            folder = Path.cwd()
        _try_writing(folder)
        return folder
    except OSError as error:
        if out_dir is not None or error.errno not in _NOT_WRITABLE:
            raise _cannot_write(folder or Path("."), error) from error

    log_file = get_log_file()
    if log_file is not None:
        try:
            _try_writing(log_file.parent)
            return log_file.parent.resolve()
        except OSError:
            pass
    raise BundleError(
        "Can't write the diagnostic bundle: neither the current folder nor the log "
        "file's folder can take it. Name a folder with --out-dir."
    )


def write_bundle(out_dir: Path | None = None) -> Path:
    """Write the bundle to a timestamped zip and return the path."""
    out_dir = _bundle_folder(out_dir)
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    zip_path = out_dir / f"memory-vault-diagnostic-{stamp}.zip"

    sections = collect_bundle()
    try:
        zf = zipfile.ZipFile(zip_path, "x", zipfile.ZIP_DEFLATED)
        try:
            with zf:
                for name, text in sections.items():
                    zf.writestr(name, text)
        except BaseException:
            # A half-written zip would pass for a bundle.
            zip_path.unlink(missing_ok=True)
            raise
    except OSError as error:
        raise _cannot_write(out_dir, error) from error

    return zip_path


def cli_diagnose(out_dir: Path | None = None) -> None:
    try:
        path = write_bundle(out_dir)
    except BundleError as error:
        print(error, file=sys.stderr)
        sys.exit(1)
    size_kb = path.stat().st_size / 1024
    print(f"Diagnostic bundle written: {path}  ({size_kb:.1f} KB)")
    print("Contents are auto-redacted (bearer tokens, passwords, mv_ tokens).")
    print("Please review before posting it to a public GitHub issue.")
    # Read from the log itself: the sweep may have hidden the line that says so.
    log_file = get_log_file()
    if log_file is not None and _TRACEBACK in _tail(log_file, APP_LOG_TAIL_LINES):
        print(
            "The log contains tracebacks, which can quote your memories. "
            "Read it before you share the bundle."
        )

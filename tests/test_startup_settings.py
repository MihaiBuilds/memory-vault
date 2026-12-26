"""
The start script and the health check of the image, and the settings they read.

The script runs for real, with two commands replaced: `sleep` returns at once,
and `memory-vault` only writes down that it was called.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from memory_vault.config import settings

REPO = Path(__file__).resolve().parent.parent
MARKER = "MARK7391"

CONNECTION_STRINGS = [
    f"postgresql://someone:{MARKER}@db/memory_vault",
    f"postgres://someone:{MARKER}@db:5432/memory_vault",
    f"host=db user=someone password='p w {MARKER}'",
    f"host=db PASSWORD = {MARKER}",
]

needs_bash = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None, reason="needs bash"
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _environment(tmp_path: Path, **env: str) -> dict[str, str]:
    return {**os.environ, "LOG_FILE": str(tmp_path / "app.jsonl"), **env}


def _import_config(tmp_path, **env: str):
    return subprocess.run(
        [sys.executable, "-c", "import memory_vault.config"],
        env=_environment(tmp_path, **env),
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("value", CONNECTION_STRINGS)
@pytest.mark.parametrize(
    "name,message",
    [
        ("DB_HOST", "DB_HOST must be a host name, not a connection string"),
        ("DB_NAME", "DB_NAME must be a database name, not a connection string"),
        ("DB_USER", "DB_USER must be a user name, not a connection string"),
        ("DB_MIGRATION_USER", "DB_MIGRATION_USER must be a user name, not a connection string"),
    ],
)
def test_a_connection_string_is_refused_and_not_shown(tmp_path, name, message, value):
    done = _import_config(tmp_path, **{name: value})

    assert done.returncode != 0
    assert done.stderr.strip().splitlines()[-1].endswith(message)
    assert MARKER not in done.stdout + done.stderr


@pytest.mark.parametrize(
    "name,value",
    [
        ("DB_HOST", "db"),
        ("DB_HOST", "silent,good"),
        ("DB_HOST", "/var/run/postgresql"),
        ("DB_HOST", "fe80::1"),
        ("DB_NAME", "password_vault"),
        ("DB_NAME", "my password"),
        # A user name with only an `@` works today and keeps working.
        ("DB_USER", "name@server"),
        ("DB_MIGRATION_USER", "name@server"),
        ("DB_USER", "first.last@example.com"),
        ("DB_HOST", "@name"),
    ],
)
def test_an_ordinary_name_is_accepted(tmp_path, name, value):
    assert _import_config(tmp_path, **{name: value}).returncode == 0


# A login and a host in one value, without a scheme in front.
LOGIN_AT_HOST = [
    f"someone:{MARKER}@db",
    f"someone:{MARKER}@db:5432/vault",
    f"someone:p@{MARKER}@db",
    f"someone:/{MARKER}@db",
    f"someone:a:{MARKER}@db",
    f"someone:p w {MARKER}@db",
    f"someone:@{MARKER}@db",
    f"name@server:{MARKER}@db",
]


@pytest.mark.parametrize("value", LOGIN_AT_HOST)
@pytest.mark.parametrize("name", ["DB_HOST", "DB_NAME", "DB_USER", "DB_MIGRATION_USER"])
def test_a_password_in_front_of_a_host_is_refused_and_not_shown(tmp_path, name, value):
    done = _import_config(tmp_path, **{name: value})

    assert done.returncode != 0
    last = done.stderr.strip().splitlines()[-1]
    assert f"{name} must be a" in last
    assert last.endswith("not a connection string")
    assert MARKER not in done.stdout + done.stderr


# ---------------------------------------------------------------------------
# scripts/start.sh
# ---------------------------------------------------------------------------


def _start(tmp_path, **env: str):
    """Run the start script. Returns the result and the memory-vault calls."""
    fake = tmp_path / "bin"
    fake.mkdir()
    calls = tmp_path / "calls.txt"
    (fake / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (fake / "memory-vault").write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\nexit 1\n')
    (fake / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    for script in fake.iterdir():
        script.chmod(0o755)

    path = f"{fake}{os.pathsep}{os.environ['PATH']}"
    done = subprocess.run(
        ["bash", str(REPO / "scripts" / "start.sh")],
        env=_environment(tmp_path, PATH=path, **env),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=180,
    )
    return done, calls.read_text().splitlines() if calls.exists() else []


def _last(done) -> str:
    """The last line on stderr, or "" when nothing was written there."""
    return (done.stderr.strip().splitlines() or [""])[-1]


@needs_bash
@pytest.mark.parametrize("port", ["abc", "5432;x"])
def test_the_start_stops_at_once_on_a_port_that_is_not_a_number(tmp_path, port):
    done, calls = _start(tmp_path, DB_PORT=port)

    assert done.returncode != 0
    assert f"DB_PORT must be an integer, got {port!r}" in _last(done)
    assert "Waiting for database" not in done.stdout
    assert calls == []


@needs_bash
@pytest.mark.parametrize("value", [CONNECTION_STRINGS[2], LOGIN_AT_HOST[1]])
@pytest.mark.parametrize("name", ["DB_HOST", "DB_NAME", "DB_USER", "DB_MIGRATION_USER"])
def test_the_start_stops_at_once_on_a_connection_string(tmp_path, name, value):
    done, calls = _start(tmp_path, **{name: value})

    assert done.returncode != 0
    assert "not a connection string" in _last(done)
    assert "Waiting for database" not in done.stdout
    assert MARKER not in done.stdout + done.stderr
    assert calls == []


@needs_bash
def test_a_port_with_spaces_around_it_works(tmp_path):
    done, calls = _start(tmp_path, DB_PORT=f" {settings.db_port} ")

    assert "Database is ready." in done.stdout
    assert calls == ["migrate"]


@needs_bash
def test_the_settings_are_read_from_the_environment_by_the_script(tmp_path):
    ran = tmp_path / "ran"
    # Pasted between quotes into Python source, this would call `open`.
    host = f"x' + str(open({str(ran)!r}, 'w').close()) + '"

    done, calls = _start(tmp_path, DB_HOST=host)

    assert not ran.exists()
    assert done.returncode == 1
    assert _last(done).startswith("ERROR: Database not reachable at host x'")
    assert calls == []


@needs_bash
def test_not_reachable_names_host_port_and_the_seconds_that_passed(tmp_path):
    port = _free_port()

    done, calls = _start(tmp_path, DB_HOST="127.0.0.1", DB_PORT=str(port))

    assert done.returncode == 1
    line = _last(done)
    match = re.fullmatch(
        rf"ERROR: Database not reachable at host 127\.0\.0\.1, port {port} "
        r"after (\d+) seconds\. Check DB_HOST and DB_PORT\.",
        line,
    )
    assert match, line
    # `sleep` is replaced here, so 30 tries take far less than 30 seconds.
    assert int(match.group(1)) < 30
    assert calls == []


# ---------------------------------------------------------------------------
# The image's health check
# ---------------------------------------------------------------------------


def _health_command() -> str:
    text = (REPO / "Dockerfile").read_text()
    return re.search(r"^HEALTHCHECK.*\\\n\s+CMD (.+)$", text, re.MULTILINE).group(1)


@pytest.mark.parametrize(
    "value,port",
    [("9000", 9000), (" 9000 ", 9000), ("", 8000), (None, 8000)],
    ids=["9000", "with spaces", "empty", "unset"],
)
def test_the_health_check_asks_the_port_of_api_port(monkeypatch, value, port):
    code = re.search(r'python -c "(.*)" \|\| exit 1$', _health_command()).group(1)
    asked = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: asked.append(url))
    if value is None:
        monkeypatch.delenv("API_PORT", raising=False)
    else:
        monkeypatch.setenv("API_PORT", value)

    exec(code, {})  # the text of our own Dockerfile

    assert asked == [f"http://localhost:{port}/api/health"]


class _Healthy(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


@needs_bash
def test_the_health_command_follows_the_app_and_fails_without_it(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Healthy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (fake / "python").chmod(0o755)

    def check(port: int) -> int:
        return subprocess.run(
            ["sh", "-c", _health_command()],
            env=_environment(
                tmp_path,
                API_PORT=str(port),
                PATH=f"{fake}{os.pathsep}{os.environ['PATH']}",
                no_proxy="localhost",
            ),
            capture_output=True,
            timeout=60,
        ).returncode

    try:
        assert check(server.server_port) == 0
    finally:
        server.shutdown()
        server.server_close()
    assert check(_free_port()) == 1

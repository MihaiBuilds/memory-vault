"""
When the database cannot be used at start, the last line says what to check.

Commands run in a process of their own, with the pool's 30 seconds shortened so
that the suite does not wait for them. Answers that a real server would be hard
to provoke into giving (still starting, another language, several lines) come
from a small stand-in that speaks just enough of the Postgres protocol.
"""

from __future__ import annotations

import os
import select
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from contextlib import suppress

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

import memory_vault.cli as cli
import memory_vault.models.db as db_module
from memory_vault.config import settings

# Holds characters that need quoting, and a plain marker that can be searched
# for in every output whatever escaping the output uses.
PASSWORD = "p'a@s\\s w:ö/#MARK7391"
MARKER = "MARK7391"

_WRAPPER = """
import sys
import memory_vault.models.db as db
seconds = float(sys.argv.pop(1))
original = db._CountingPool.__init__
def shortened(self, *args, **kwargs):
    kwargs["timeout"] = seconds
    original(self, *args, **kwargs)
db._CountingPool.__init__ = shortened
from memory_vault.cli import main
main()
"""


def _run(tmp_path, *command: str, pool_timeout: float = 2.0, **env: str):
    log_file = tmp_path / "app.jsonl"
    done = subprocess.run(
        [sys.executable, "-c", _WRAPPER, str(pool_timeout), *command],
        env={**os.environ, "LOG_FILE": str(log_file), "LOG_LEVEL": "DEBUG", **env},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=90,
    )
    done.log = log_file.read_text(encoding="utf-8") if log_file.exists() else ""
    return done


def _last_line(done) -> str:
    assert done.returncode == 1, done.stdout + done.stderr
    assert "Traceback" not in done.stderr, done.stderr[-3000:]
    line = done.stderr.rstrip("\n").split("\n")[-1]
    assert line.startswith("ERROR: "), line
    return line


def _nothing_shows_the_marker(done) -> None:
    for output in (done.stdout, done.stderr, done.log):
        assert MARKER not in output


def _check(line: str) -> str:
    return line[line.rindex("Check ") :]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class StandIn:
    """Answers each connection with one FATAL error, then optionally steps aside.

    With `forward_after`, a connection made that many seconds after the start
    is passed on to the real test database.
    """

    def __init__(self, message: str, forward_after: float | None = None) -> None:
        self.message = message
        self.forward_after = forward_after
        self.started = time.monotonic()
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(32)
        self.port = self.listener.getsockname()[1]
        self.answered = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self.listener.close()

    def _accept(self) -> None:
        with suppress(OSError):
            while True:
                client, _ = self.listener.accept()
                threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        with client, suppress(OSError):
            waited = time.monotonic() - self.started
            if self.forward_after is not None and waited >= self.forward_after:
                self._forward(client)
            else:
                self._refuse(client)

    def _refuse(self, client: socket.socket) -> None:
        while True:
            length = struct.unpack("!I", client.recv(4, socket.MSG_WAITALL))[0]
            body = client.recv(length - 4, socket.MSG_WAITALL)
            # The requests for TLS and GSS encryption come first: say no to both.
            if body[:4] in (struct.pack("!I", 80877103), struct.pack("!I", 80877104)):
                client.sendall(b"N")
                continue
            break
        fields = b"SFATAL\0VFATAL\0C57P03\0M" + self.message.encode() + b"\0\0"
        client.sendall(b"E" + struct.pack("!I", len(fields) + 4) + fields)
        self.answered += 1

    def _forward(self, client: socket.socket) -> None:
        with socket.create_connection((settings.db_host, settings.db_port)) as server:
            peers = {client: server, server: client}
            while True:
                ready, _, _ = select.select(list(peers), [], [], 30)
                if not ready:
                    return
                for source in ready:
                    data = source.recv(65536)
                    if not data:
                        return
                    peers[source].sendall(data)


@pytest.fixture
def stand_in():
    made: list[StandIn] = []

    def make(*args, **kwargs) -> StandIn:
        made.append(StandIn(*args, **kwargs))
        return made[-1]

    yield make
    for server in made:
        server.close()


# ---------------------------------------------------------------------------
# Wrong settings, against the real test database
# ---------------------------------------------------------------------------


def test_a_wrong_password_names_the_user_and_password_settings(tmp_path):
    done = _run(tmp_path, "status", DB_PASSWORD=PASSWORD)

    line = _last_line(done)
    for part in (
        f"host {settings.db_host},",
        f"port {settings.db_port},",
        f"database {settings.db_name},",
        f"user {settings.db_user}.",
        "password authentication failed",
    ):
        assert part in line
    assert _check(line) == "Check DB_USER and DB_PASSWORD."
    _nothing_shows_the_marker(done)


def test_a_wrong_database_name_is_shown_and_named(tmp_path):
    done = _run(tmp_path, "status", DB_NAME="no_such_database")

    line = _last_line(done)
    assert "database no_such_database," in line
    # Postgres ends its words without a full stop; the line adds one.
    assert 'database "no_such_database" does not exist. Check ' in line
    assert _check(line) == "Check DB_NAME."


def test_a_wrong_user_is_shown(tmp_path):
    done = _run(tmp_path, "status", DB_USER="no_such_user")

    line = _last_line(done)
    assert "user no_such_user." in line
    assert _check(line) == "Check DB_USER and DB_PASSWORD."


@pytest.mark.parametrize(
    "env",
    [
        {"DB_MIGRATION_USER": "no_such_migrator"},
        {"DB_MIGRATION_USER": "no_such_migrator", "DB_MIGRATION_PASSWORD": PASSWORD},
    ],
)
def test_migrate_names_the_migration_login(tmp_path, env):
    done = _run(tmp_path, "migrate", **env)

    line = _last_line(done)
    assert "user no_such_migrator." in line
    assert _check(line) == "Check DB_MIGRATION_USER and DB_MIGRATION_PASSWORD."
    # The line must come after what was printed before it.
    assert "Applying migrations as: no_such_migrator" in done.stdout
    _nothing_shows_the_marker(done)


@pytest.mark.parametrize(
    "command",
    [("scheduler",), ("search", "anything"), ("space", "list"), ("token", "list")],
    ids=lambda command: command[0],
)
def test_other_commands_end_with_the_same_line(tmp_path, command):
    done = _run(tmp_path, *command, DB_PASSWORD=PASSWORD)

    assert _check(_last_line(done)) == "Check DB_USER and DB_PASSWORD."
    _nothing_shows_the_marker(done)


@pytest.mark.parametrize(
    "value", [f"someone://a:{MARKER}@b", f"someone:{MARKER}@db"], ids=["url", "login-at-host"]
)
@pytest.mark.parametrize(
    "name,command",
    [
        ("DB_HOST", "status"),
        ("DB_NAME", "status"),
        ("DB_USER", "status"),
        ("DB_USER", "api"),
        ("DB_USER", "scheduler"),
        ("DB_MIGRATION_USER", "migrate"),
        ("DB_USER", "diagnose"),
        ("DB_MIGRATION_USER", "diagnose"),
    ],
)
def test_a_password_in_a_setting_is_nowhere_in_the_output(tmp_path, name, command, value):
    out_dir = tmp_path / "bundle"
    out_dir.mkdir()
    extra = ("--out-dir", str(out_dir)) if command == "diagnose" else ()

    done = _run(tmp_path, command, *extra, **{name: value})

    assert done.returncode != 0
    assert "not a connection string" in done.stderr.rstrip("\n").split("\n")[-1]
    assert "Applying migrations as" not in done.stdout
    _nothing_shows_the_marker(done)
    # No bundle is written, so there is no env.txt that could hold the value.
    assert list(out_dir.iterdir()) == []


def test_the_line_hides_a_url_in_one_of_its_values():
    error = db_module.DatabaseUnavailable(
        "timeout",
        server_words="no answer from the database server",
        migration_login=False,
    )
    error.user = f"someone://a:{MARKER}@b"

    line = cli._database_error_line(error)

    assert "user [redacted]." in line
    assert MARKER not in line


@pytest.fixture
def role_with_an_at_sign():
    """A real login whose name holds an `@`, as some hosted servers name theirs."""
    name, password = f"name{uuid.uuid4().hex[:8]}@server", "pw@with:signs/in"
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        conn.execute(f"CREATE ROLE \"{name}\" LOGIN PASSWORD '{password}'")
        conn.execute(f'GRANT pg_read_all_data TO "{name}"')
        try:
            yield name, password
        finally:
            conn.execute(f'DROP ROLE "{name}"')


def test_a_user_name_with_an_at_sign_connects(tmp_path, role_with_an_at_sign):
    name, password = role_with_an_at_sign

    done = _run(tmp_path, "status", DB_USER=name, DB_PASSWORD=password)

    assert done.returncode == 0, done.stderr[-3000:]
    assert "Database: healthy" in done.stdout


def test_a_migration_user_name_with_an_at_sign_connects(tmp_path, role_with_an_at_sign):
    name, password = role_with_an_at_sign

    done = _run(tmp_path, "migrate", DB_MIGRATION_USER=name, DB_MIGRATION_PASSWORD=password)

    assert done.returncode == 0, done.stderr[-3000:]
    assert f"Applying migrations as: {name}" in done.stdout


# ---------------------------------------------------------------------------
# `memory-vault api` run directly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "env,check",
    [
        ({"DB_PASSWORD": PASSWORD}, "Check DB_USER and DB_PASSWORD."),
        ({"DB_NAME": "no_such_database"}, "Check DB_NAME."),
        ({"DB_HOST": "127.0.0.1", "DB_PORT": "1"}, "Check DB_HOST and DB_PORT."),
    ],
    ids=["password", "database", "unreachable"],
)
def test_the_api_ends_with_one_error_line(tmp_path, env, check):
    done = _run(tmp_path, "api", API_HOST="127.0.0.1", API_PORT=str(_free_port()), **env)

    assert _check(_last_line(done)) == check
    everything = (done.stdout + done.stderr).splitlines()
    assert [x for x in everything if x.startswith("ERROR")] == [_last_line(done)]
    assert "Traceback" not in done.stdout + done.stderr + done.log
    _nothing_shows_the_marker(done)


def test_the_api_still_says_why_its_port_cannot_be_used(tmp_path):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()

        done = _run(tmp_path, "api", API_HOST="127.0.0.1", API_PORT=str(taken.getsockname()[1]))

    # Uvicorn's own exit code for a start that failed.
    assert done.returncode == 3
    # Windows words this differently; the number is the system's own for "address in use".
    reason = "10048" if sys.platform == "win32" else "address already in use"
    assert reason in done.stderr.lower()
    assert "Cannot use the database" not in done.stderr


class Cable:
    """A TCP path to the test database that can be pulled and put back."""

    def __init__(self) -> None:
        self.pulled = False
        self.open: list[socket.socket] = []
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(32)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def pull(self) -> None:
        self.pulled = True
        for end in self.open:
            with suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        self.pull()
        self.listener.close()

    def _accept(self) -> None:
        with suppress(OSError):
            while True:
                client, _ = self.listener.accept()
                if self.pulled:
                    client.close()
                    continue
                server = socket.create_connection((settings.db_host, settings.db_port))
                self.open += [client, server]
                for pair in ((client, server), (server, client)):
                    threading.Thread(target=self._copy, args=pair, daemon=True).start()

    @staticmethod
    def _copy(source: socket.socket, target: socket.socket) -> None:
        with suppress(OSError):
            while data := source.recv(65536):
                target.sendall(data)
        with suppress(OSError):
            target.shutdown(socket.SHUT_RDWR)


def _status_of(url: str) -> int | None:
    try:
        with urllib.request.urlopen(url, timeout=60) as answer:
            return answer.status
    except urllib.error.HTTPError as answer:
        return answer.code
    except OSError:
        return None


def test_a_running_api_answers_503_while_the_database_is_away(tmp_path):
    cable, port = Cable(), _free_port()
    env = {
        **os.environ,
        "LOG_FILE": str(tmp_path / "app.jsonl"),
        "DB_HOST": "127.0.0.1",
        "DB_PORT": str(cable.port),
        "API_HOST": "127.0.0.1",
        "API_PORT": str(port),
        "API_AUTH_ENABLED": "false",
    }
    process = subprocess.Popen(
        [sys.executable, "-c", _WRAPPER, "2", "api"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}/api"
    try:
        deadline = time.monotonic() + 60
        while _status_of(f"{base}/health") != 200:
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.2)

        cable.pull()
        assert _status_of(f"{base}/spaces") == 503
        # The health route reuses its database answer for a few seconds.
        deadline = time.monotonic() + 30
        while _status_of(f"{base}/health") != 503:
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.5)

        cable.pulled = False
        deadline = time.monotonic() + 60
        while _status_of(f"{base}/spaces") != 200:
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.2)
    finally:
        process.kill()
        process.wait()
        cable.close()


def test_nothing_listening_names_host_and_port(tmp_path):
    port = _free_port()

    done = _run(tmp_path, "status", DB_HOST="127.0.0.1", DB_PORT=str(port))

    line = _last_line(done)
    assert f"port {port}," in line
    assert _check(line) == "Check DB_HOST and DB_PORT."


# ---------------------------------------------------------------------------
# Answers from the stand-in
# ---------------------------------------------------------------------------


def _against(server: StandIn, tmp_path, **kwargs):
    env = {"DB_HOST": "127.0.0.1", "DB_PORT": str(server.port), **kwargs.pop("env", {})}
    return _run(tmp_path, "status", **kwargs, **env)


@pytest.mark.parametrize(
    "message",
    [
        "the database system is starting up",
        "the database system is in recovery mode",
        "the database system is not yet accepting connections",
    ],
)
def test_a_database_that_is_still_starting_blames_no_setting(tmp_path, stand_in, message):
    done = _against(stand_in(message), tmp_path)

    line = _last_line(done)
    assert message in line
    assert "still starting" in line
    assert "DB_" not in line


def test_the_start_waits_while_the_database_is_starting(tmp_path, stand_in):
    server = stand_in("the database system is starting up", forward_after=4)

    done = _against(server, tmp_path, pool_timeout=30)

    assert done.returncode == 0, done.stderr[-2000:]
    assert "Database: healthy" in done.stdout
    assert server.answered >= 1


def test_an_answer_in_another_language_is_shown_with_all_login_settings(tmp_path, stand_in):
    message = "Passwort-Authentifizierung für Benutzer »memory_vault« fehlgeschlagen"

    line = _last_line(_against(stand_in(message), tmp_path))

    assert message in line
    assert _check(line) == "Check DB_HOST, DB_PORT, DB_NAME, DB_USER and DB_PASSWORD."


def test_several_lines_and_control_characters_give_one_line(tmp_path, stand_in):
    done = _against(stand_in("first part\nsecond\x1b[31m part\r\nthird part"), tmp_path)

    line = _last_line(done)
    assert "first part second?[31m part third part" in line
    assert "\x1b" not in line and "\r" not in line


def test_a_failure_on_two_addresses_gives_one_line(tmp_path, stand_in):
    server = stand_in("no thanks")

    line = _last_line(_against(server, tmp_path, env={"DB_HOST": "127.0.0.1,localhost"}))

    assert "Multiple connection attempts failed" in line
    assert line.count("no thanks") >= 2


# ---------------------------------------------------------------------------
# The error inside the program
# ---------------------------------------------------------------------------


async def test_the_error_itself_says_nothing_about_the_settings(monkeypatch):
    """The API and MCP server can put this error into an answer or a log."""
    monkeypatch.setattr(db_module, "_pool", None)
    original = db_module._CountingPool.__init__

    def shortened(self, *args, **kwargs):
        kwargs["timeout"] = 1
        original(self, *args, **kwargs)

    monkeypatch.setattr(db_module._CountingPool, "__init__", shortened)
    wrong = make_conninfo(settings.database_url, password=f"wrong-{uuid.uuid4().hex}")

    with pytest.raises(psycopg.OperationalError) as info:
        await db_module.init_pool(min_size=1, max_size=1, conninfo=wrong)

    error = info.value
    assert str(error) == "couldn't get a connection after 1.00 sec"
    assert "password authentication failed" in getattr(error, "server_words", "")
    shown = "".join(traceback.format_exception(error))
    assert "password authentication failed" not in shown
    assert error.__suppress_context__
    assert db_module._pool is None


def test_what_migrate_prints_first_is_written_at_once(tmp_path):
    """A container joins stdout and stderr as they are written.

    A line that waits in the buffer until the end can then land after the error
    line, which has to be the last one.
    """
    env = {
        **os.environ,
        "LOG_FILE": str(tmp_path / "app.jsonl"),
        "DB_MIGRATION_USER": "no_such_migrator",
    }
    env.pop("PYTHONUNBUFFERED", None)
    process = subprocess.Popen(
        [sys.executable, "-c", _WRAPPER, "6", "migrate"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        first = process.stdout.readline()
        arrived = time.monotonic()
        process.wait(timeout=60)
    finally:
        process.kill()
        process.stdout.close()

    assert first.strip() == "Applying migrations as: no_such_migrator"
    assert time.monotonic() - arrived > 3, "the line arrived only when the command ended"

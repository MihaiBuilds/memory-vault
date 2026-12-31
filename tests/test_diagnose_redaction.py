"""
Redaction sweep tests for `memory-vault diagnose`.

Discipline (never log content) is the primary defence — these tests verify
the secondary sweep that scrubs accidental leaks before zipping.
"""

from __future__ import annotations

import errno
import io
import json
import os
import socket
import tempfile
import time
import zipfile
from datetime import datetime

import pytest

from memory_vault import diagnose
from memory_vault.diagnose import (
    _collect_env,
    _redact_line,
    _redact_log_text,
    write_bundle,
)
from memory_vault.redaction import redact_secrets


class TestRedactLine:
    def test_bearer_token_redacted(self):
        line = "Authorization: Bearer mv_abc123XYZ_long_token_value"
        out = _redact_line(line)
        assert "mv_abc123XYZ_long_token_value" not in out
        assert "Bearer ***" in out

    def test_bearer_case_insensitive(self):
        line = "auth header: bearer ABC123def456"
        out = _redact_line(line)
        assert "ABC123def456" not in out
        assert "***" in out

    def test_mv_token_redacted_anywhere(self):
        line = "request used token mv_abcdefghij1234567890 to authenticate"
        out = _redact_line(line)
        assert "mv_abcdefghij1234567890" not in out
        assert "mv_***" in out

    def test_password_kv_in_dsn_redacted(self):
        line = "connecting to postgres://user:password=hunter2_secret@host/db"
        out = _redact_line(line)
        assert "hunter2_secret" not in out

    def test_json_password_field_redacted(self):
        line = '{"db_password": "hunter2", "host": "localhost"}'
        out = _redact_line(line)
        assert "hunter2" not in out
        assert "localhost" in out  # non-sensitive value preserved

    def test_api_key_redacted(self):
        line = "OPENAI_API_KEY=sk-proj-abc123xyz789"
        out = _redact_line(line)
        assert "sk-proj-abc123xyz789" not in out

    def test_safe_text_unchanged(self):
        line = 'INFO: ingested chunk 7d00ae23 into space "default"'
        out = _redact_line(line)
        assert out == line


class TestTokensAndPostgresPasswords:
    """Audit findings 18 and 7: the forms the first sweep let through."""

    SECRET = "s3cr3t-value"
    DASH_EARLY = "mv_" + "ab-Cd" + "Xy_Zq" + "0123456789" * 3 + "abc"
    UNDERSCORE_LATE = "mv_" + "AbCdEfGhIj" + "kLmNo_pQrS" + "0123456789" * 2 + "abc"
    PLAIN = "mv_" + "AbCdEfGhIj" * 4 + "KlM"

    def test_a_token_with_a_dash_in_its_first_ten_characters(self):
        out = _redact_line(f"request used {self.DASH_EARLY} to authenticate")
        assert self.DASH_EARLY[3:] not in out
        assert "ab-Cd" not in out
        assert "Xy_Zq" not in out
        assert "0123456789" not in out

    def test_a_token_with_an_underscore_later(self):
        out = _redact_line(f"token {self.UNDERSCORE_LATE} seen")
        assert "pQrS" not in out
        assert self.UNDERSCORE_LATE[3:] not in out

    def test_a_token_with_neither(self):
        out = _redact_line(f"token {self.PLAIN} seen")
        assert self.PLAIN[3:] not in out
        assert "KlM" not in out

    def test_create_role_password_in_single_quotes(self):
        out = _redact_line(f"STATEMENT:  CREATE ROLE r LOGIN PASSWORD '{self.SECRET}'")
        assert self.SECRET not in out
        assert "CREATE ROLE r LOGIN" in out

    def test_password_in_double_quotes(self):
        out = _redact_line(f'STATEMENT:  ALTER ROLE r PASSWORD "{self.SECRET}"')
        assert self.SECRET not in out

    def test_any_letter_case(self):
        out = _redact_line(f"statement: create role r login password '{self.SECRET}'")
        assert self.SECRET not in out

    def test_a_doubled_quote_inside_the_value_hides_what_follows_it(self):
        out = _redact_line("CREATE ROLE r PASSWORD 'ab''cd' VALID UNTIL 'infinity'")
        assert "ab" not in out
        assert "cd" not in out
        assert "VALID UNTIL" in out

    def test_encrypted_password(self):
        out = _redact_line(f"ALTER ROLE r ENCRYPTED PASSWORD '{self.SECRET}'")
        assert self.SECRET not in out

    def test_a_password_that_is_cut_off_before_the_closing_quote(self):
        out = _redact_line(f"CREATE ROLE r PASSWORD '{self.SECRET} and the rest of the line")
        assert self.SECRET not in out
        assert "rest of the line" not in out


class TestRedactLogText:
    def test_multiline_each_line_processed(self):
        text = "line one — Bearer abc123\nline two — clean\nline three — mv_xyz1234567890abc"
        out = _redact_log_text(text)
        assert "abc123" not in out
        assert "mv_xyz1234567890abc" not in out
        assert "line two — clean" in out


class TestCollectEnv:
    def test_password_env_redacted(self, monkeypatch):
        monkeypatch.setenv("DB_PASSWORD", "hunter2")
        monkeypatch.setenv("DB_HOST", "localhost")
        env = _collect_env()
        assert env["DB_PASSWORD"] == "***"
        assert env["DB_HOST"] == "localhost"

    def test_unrelated_env_filtered_out(self, monkeypatch):
        monkeypatch.setenv("HOME", "/Users/somebody")
        monkeypatch.setenv("PATH", "/usr/bin")
        env = _collect_env()
        assert "HOME" not in env
        assert "PATH" not in env

    def test_token_substring_redacted(self, monkeypatch):
        monkeypatch.setenv("API_SECRET_TOKEN", "supersecret")
        env = _collect_env()
        assert env["API_SECRET_TOKEN"] == "***"


class TestWriteBundle:
    def test_zip_contains_expected_files(self, tmp_path, monkeypatch):
        # Isolate from real env / cwd
        monkeypatch.setenv("LOG_FILE", str(tmp_path / "no-such-log.jsonl"))
        zip_path = write_bundle(out_dir=tmp_path)
        assert zip_path.exists()
        assert zip_path.suffix == ".zip"
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
        expected = {
            "manifest.json",
            "app.jsonl",
            "status.txt",
            "system.txt",
            "env.txt",
            "docker.txt",
        }
        assert expected.issubset(names)

    def test_zip_filename_pattern(self, tmp_path):
        zip_path = write_bundle(out_dir=tmp_path)
        assert zip_path.name.startswith("memory-vault-diagnostic-")
        assert zip_path.name.endswith(".zip")

    def test_app_log_content_redacted_in_bundle(self, tmp_path, monkeypatch):
        # Plant a fake log file with a leaking bearer token
        log_file = tmp_path / "fake.jsonl"
        log_file.write_text(
            '{"event": "request", "auth": "Bearer mv_leaktoken123456"}\n'
            '{"event": "ok", "chunk_id": "abc"}\n'
        )
        monkeypatch.setenv("LOG_FILE", str(log_file))
        zip_path = write_bundle(out_dir=tmp_path)
        with zipfile.ZipFile(zip_path) as zf:
            log_content = zf.read("app.jsonl").decode()
        assert "mv_leaktoken123456" not in log_content
        assert "Bearer ***" in log_content
        assert "chunk_id" in log_content  # safe identifier preserved


# Made-up values, put together from pieces so that no line here looks like a key.
FIRST = "zzq" + "first"
SECOND = "zzq" + "second"
TAIL = "Zq9x" * 6


def _alone_and_logged(line: str) -> list[str]:
    logged = json.dumps({"event": f"before {line} after", "level": "info"})
    return [line, logged]


QUOTED_FORMS = [
    f'password=\\"{FIRST} {SECOND}\\"',
    f'"password": "{FIRST} {SECOND}"',
    f"password='{FIRST} {SECOND}'",
    f'password="{FIRST} {SECOND}',
    f"password='{FIRST} {SECOND}",
    f'password=\\"{FIRST} {SECOND}',
    f'password=\\\\\\"{FIRST} {SECOND}\\\\\\"',
    f"password='{FIRST} ümlaut/{SECOND}+='",
]

HEADER_FORMS = [
    f"Authorization: Basic {FIRST}{SECOND}",
    f"Authorization: Token {FIRST}{SECOND}",
    f'"Authorization": "Basic {FIRST}{SECOND}"',
    f'"Authorization": "Token {FIRST}{SECOND}"',
    f'\\"Authorization\\": \\"Basic {FIRST}{SECOND}\\"',
    f'\\"Authorization\\": \\"Token {FIRST}{SECOND}\\"',
    f"postgresql://user:{FIRST}@host/db {SECOND}.example",
]

SQL_FORMS = [
    f"PASSWORD E'{FIRST}\\'{SECOND}'",
    f"PASSWORD E'{FIRST}\\'{SECOND}",
    f"PASSWORD U&'{FIRST} {SECOND}'",
    f"PASSWORD U&'{FIRST} {SECOND}",
    f"PASSWORD $${FIRST} {SECOND}$$",
    f"PASSWORD $${FIRST} {SECOND}",
    f"PASSWORD $x${FIRST} {SECOND}$x$",
    f"PASSWORD $x${FIRST} {SECOND}",
    f'PASSWORD "{FIRST} {SECOND}"',
    f"PASSWORD '{FIRST} {SECOND}",
]


class TestMoreForms:
    @pytest.mark.parametrize("form", QUOTED_FORMS + SQL_FORMS)
    def test_no_part_of_a_password_is_left(self, form):
        for line in _alone_and_logged(form):
            out = _redact_line(line)
            assert FIRST not in out and SECOND not in out, out

    @pytest.mark.parametrize("form", HEADER_FORMS)
    def test_no_part_of_a_header_or_address_value_is_left(self, form):
        for line in _alone_and_logged(form):
            out = _redact_line(line)
            assert FIRST not in out, out

    @pytest.mark.parametrize("prefix", ["sk-", "ghp_", "hf_", "eyJ"])
    def test_a_key_without_a_name_in_front(self, prefix):
        key = prefix + TAIL[:16]
        dotted = prefix + TAIL + "." + FIRST + "." + SECOND
        for value in (key, dotted):
            for line in _alone_and_logged(f"got {value}") + [json.dumps(f"a\n{value}")]:
                out = _redact_line(line)
                assert TAIL[:16] not in out and FIRST not in out and SECOND not in out, out

    @pytest.mark.parametrize(
        "line",
        [
            "task-scheduler-loop-iteration-finished in 3 seconds",
            "disk-usage-report-for-every-space was written",
            "the sk-short and ghp_tiny names stay",
            '{"event": "request done", "level": "info", "request_id": "7d00ae23"}',
            "no password supplied for this user",
        ],
    )
    def test_a_line_without_a_secret_stays(self, line):
        assert _redact_line(line) == line

    @pytest.mark.parametrize(
        "address",
        [
            "http://localhost:1234/v1",
            "x" * 200 + "postgresql://host/db",
            "postgresql+psycopg://host/db",
        ],
    )
    def test_every_address_is_hidden(self, address):
        out = _redact_line(f"see {address} now")
        assert "://" not in out

    @pytest.mark.parametrize(
        "text",
        [
            "password" * 20_000,
            "a." * 80_000,
            "a-" * 80_000,
            "PASSWORD $x$" + "a " * 80_000,
            'password=\\"' * 13_334,
        ],
        ids=["password", "a-dot", "a-dash", "dollar-quote", "escaped-quotes"],
    )
    @pytest.mark.parametrize("hide", [_redact_line, redact_secrets])
    def test_long_lines_stay_fast(self, hide, text):
        start = time.perf_counter()
        hide(text)
        assert time.perf_counter() - start < 10.0


def _bundle(tmp_path, monkeypatch, log: str, output: str = "") -> dict[str, str]:
    """A bundle whose log is `log` and whose commands all answer `output`."""
    log_file = tmp_path / "app.jsonl"
    log_file.write_text(log, encoding="utf-8")
    monkeypatch.setenv("LOG_FILE", str(log_file))
    monkeypatch.setattr(diagnose, "_run", lambda cmd, timeout=10.0: (0, output))
    monkeypatch.setattr(diagnose, "_has_docker", lambda: True)
    monkeypatch.setattr(diagnose, "_in_container", lambda: False)
    with zipfile.ZipFile(write_bundle(out_dir=tmp_path)) as zf:
        return {name: zf.read(name).decode() for name in zf.namelist()}


class TestSweepOverEveryFile:
    def test_secrets_are_hidden_in_every_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DB_HOST", f"postgresql://user:{FIRST}@host")
        planted = f"password='{FIRST} {SECOND}'"
        files = _bundle(tmp_path, monkeypatch, log=planted + "\n", output=planted)
        for name, text in files.items():
            assert FIRST not in text and SECOND not in text, name

    def test_the_computer_name_is_not_added(self, tmp_path, monkeypatch):
        monkeypatch.setattr(socket, "gethostname", lambda: "zzq-made-up-computer")
        files = _bundle(tmp_path, monkeypatch, log="ok\n")
        for name, text in files.items():
            assert "zzq-made-up-computer" not in text, name
        assert "hostname" not in files["manifest.json"] + files["system.txt"]
        json.loads(files["manifest.json"])


class TestHomeFolder:
    def test_it_is_written_as_a_tilde_in_every_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", "/home/zzqal")
        monkeypatch.setenv("LOG_DIR", "/home/zzqal/logs")
        log = json.dumps({"path": "/home/zzqal/app", "repr": repr("\\home\\zzqal\\x")})
        output = "in /home/zzqal. and \\\\home\\\\zzqal\\\\y and /home/zzqal\n"
        files = _bundle(tmp_path, monkeypatch, log=log, output=output)
        for name, text in files.items():
            assert "zzqal" not in text, name
        assert "~/app" in files["app.jsonl"]
        assert "LOG_DIR=~/logs" in files["env.txt"]

    def test_only_whole_folder_names(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", "/home/al")
        others = "/home/alice /home/al-2 /home/al.bak /home/al_x"
        files = _bundle(tmp_path, monkeypatch, log=others)
        assert files["app.jsonl"] == others

    def test_a_home_with_letters_that_the_log_escapes(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", "/home/zzqü")
        files = _bundle(tmp_path, monkeypatch, log=json.dumps({"path": "/home/zzqü/a"}))
        assert "zzq" not in files["app.jsonl"]

    def test_a_very_long_run_of_backslashes_stays_fast(self, monkeypatch):
        monkeypatch.setenv("HOME", "/home/zzqal")
        monkeypatch.delenv("USERPROFILE", raising=False)
        pattern = diagnose._home_pattern()
        start = time.perf_counter()
        pattern.sub("~", "\\" * 100_000)
        assert time.perf_counter() - start < 10.0
        doubled = "\\\\home\\\\zzqal\\\\y"
        assert pattern.sub("~", doubled) == "~\\\\y"

    @pytest.mark.parametrize("home", ["/", "", None])
    def test_nothing_is_replaced_without_a_home(self, tmp_path, monkeypatch, home):
        if home is None:
            monkeypatch.delenv("HOME", raising=False)
        else:
            monkeypatch.setenv("HOME", home)
        monkeypatch.delenv("USERPROFILE", raising=False)
        files = _bundle(tmp_path, monkeypatch, log="a / b /home/zzqal\n")
        assert files["app.jsonl"] == "a / b /home/zzqal"


class TestTracebackWarning:
    WARNING = (
        "The log contains tracebacks, which can quote your memories. "
        "Read it before you share the bundle."
    )

    def _printed(self, tmp_path, monkeypatch, capsys, log: str) -> str:
        log_file = tmp_path / "app.jsonl"
        log_file.write_text(log)
        monkeypatch.setenv("LOG_FILE", str(log_file))
        monkeypatch.setattr(diagnose, "_run", lambda cmd, timeout=10.0: (0, ""))
        diagnose.cli_diagnose(tmp_path)
        return capsys.readouterr().out

    def test_a_log_with_a_traceback_is_named(self, tmp_path, monkeypatch, capsys):
        log = json.dumps({"exception": "Traceback (most recent call last):\n  x"})
        assert self.WARNING in self._printed(tmp_path, monkeypatch, capsys, log).splitlines()

    def test_also_when_the_line_is_hidden_from_that_word_on(self, tmp_path, monkeypatch, capsys):
        log = 'password="open Traceback (most recent call last): x'
        assert self.WARNING in self._printed(tmp_path, monkeypatch, capsys, log)

    def test_a_log_without_one_is_not(self, tmp_path, monkeypatch, capsys):
        out = self._printed(tmp_path, monkeypatch, capsys, '{"event": "ok"}\n')
        assert self.WARNING not in out


def _read_only(monkeypatch, *folders, code=errno.EROFS):
    """Writing inside `folders` fails as on a read-only file system, also for root.

    Returns the list of the refused paths, one for each try.
    """
    real_open, real_os_open, real_mkdir = io.open, os.open, os.mkdir
    refused = []

    def refuse(path):
        if not isinstance(path, int):
            where = os.path.abspath(os.fsdecode(path))
            if any(where.startswith(os.path.join(str(f), "")) for f in folders):
                refused.append(where)
                raise OSError(code, os.strerror(code), where)

    def fake_open(file, mode="r", *args, **kwargs):
        if set(mode) & set("wax+"):
            refuse(file)
        return real_open(file, mode, *args, **kwargs)

    def fake_os_open(path, flags, *args, **kwargs):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
            refuse(path)
        return real_os_open(path, flags, *args, **kwargs)

    def fake_mkdir(path, *args, **kwargs):
        refuse(path)
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(io, "open", fake_open)
    monkeypatch.setattr(os, "open", fake_os_open)
    monkeypatch.setattr(os, "mkdir", fake_mkdir)
    return refused


class TestWhereTheZipGoes:
    @pytest.fixture
    def folders(self, tmp_path, monkeypatch):
        """The current folder and the log's folder, apart."""
        here, logs = tmp_path / "here", tmp_path / "logs"
        here.mkdir()
        logs.mkdir()
        (logs / "app.jsonl").write_text('{"event": "ok"}\n')
        monkeypatch.chdir(here)
        monkeypatch.setenv("LOG_FILE", str(logs / "app.jsonl"))
        monkeypatch.setattr(diagnose, "_run", lambda cmd, timeout=10.0: (0, ""))
        monkeypatch.setattr(diagnose, "_has_docker", lambda: False)
        return here, logs

    def _fails_with(self, capsys, out_dir=None) -> str:
        with pytest.raises(SystemExit) as stop:
            diagnose.cli_diagnose(out_dir)
        assert stop.value.code == 1
        printed = capsys.readouterr()
        assert printed.out == ""
        assert len(printed.err.splitlines()) == 1
        return printed.err

    @pytest.mark.parametrize("taken_by", ["file", "symlink"])
    def test_a_file_with_the_zips_name_is_left_as_it_is(
        self, folders, monkeypatch, capsys, taken_by
    ):
        here, _ = folders

        class SameSecond(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2000, 1, 2, 3, 4, 5)

        monkeypatch.setattr(diagnose, "datetime", SameSecond)
        taken = here / "memory-vault-diagnostic-2000-01-02-030405.zip"
        holds_the_text = taken if taken_by == "file" else here / "other-file"
        holds_the_text.write_text("keep me")
        if taken_by == "symlink":
            taken.symlink_to(holds_the_text)

        err = self._fails_with(capsys, here)

        assert str(here) in err
        assert taken.is_symlink() == (taken_by == "symlink")
        assert holds_the_text.read_text() == "keep me"
        assert sorted(here.iterdir()) == sorted({taken, holds_the_text})

    def test_a_writable_current_folder_gets_the_zip(self, folders, capsys):
        here, logs = folders
        diagnose.cli_diagnose()
        (made,) = here.iterdir()
        assert made.suffix == ".zip"
        assert f"Diagnostic bundle written: {made}" in capsys.readouterr().out
        assert [p.name for p in logs.iterdir()] == ["app.jsonl"]

    def test_next_to_the_log_when_the_current_folder_is_read_only(
        self, folders, monkeypatch, capsys
    ):
        here, logs = folders
        _read_only(monkeypatch, here)
        diagnose.cli_diagnose()
        (made,) = logs.glob("*.zip")
        assert f"Diagnostic bundle written: {made}" in capsys.readouterr().out
        with zipfile.ZipFile(made) as zf:
            assert "app.jsonl" in zf.namelist()
        assert sorted(p.name for p in logs.iterdir()) == ["app.jsonl", made.name]
        assert not list(here.iterdir())

    def test_both_folders_read_only(self, folders, monkeypatch, capsys):
        here, logs = folders
        _read_only(monkeypatch, here, logs)
        assert "--out-dir" in self._fails_with(capsys)
        assert [p.name for p in logs.iterdir()] == ["app.jsonl"]

    def test_read_only_and_no_log_file(self, folders, monkeypatch, capsys):
        here, logs = folders
        monkeypatch.setenv("LOG_FILE", str(logs / "none.jsonl"))
        _read_only(monkeypatch, here)
        assert "--out-dir" in self._fails_with(capsys)

    @pytest.mark.parametrize("below", ["", "new"])
    def test_a_named_folder_that_is_read_only(self, folders, tmp_path, monkeypatch, capsys, below):
        _, logs = folders
        named = tmp_path / "named"
        named.mkdir()
        _read_only(monkeypatch, named)
        out_dir = named / below if below else named
        assert str(out_dir) in self._fails_with(capsys, out_dir)
        assert not list(named.iterdir())
        assert not list(logs.glob("*.zip"))

    def test_a_denied_folder_gets_one_try(self, folders, tmp_path, monkeypatch, capsys):
        named = tmp_path / "named"
        named.mkdir()
        with monkeypatch.context() as patch:
            refused = _read_only(patch, named, code=errno.EACCES)
            # `tempfile.mkstemp` tries again after a denial where os.name is "nt".
            patch.setattr(os, "name", "nt")
            patch.setattr(tempfile, "TMP_MAX", 5)
            error = self._fails_with(capsys, named)
        assert len(refused) == 1, refused
        assert os.strerror(errno.EACCES) in error
        assert not list(named.iterdir())

    def test_a_named_folder_that_is_a_file(self, folders, tmp_path, capsys):
        named = tmp_path / "a-file"
        named.write_text("x")
        assert str(named) in self._fails_with(capsys, named)

    def test_a_full_disk_leaves_no_zip_behind(self, folders, monkeypatch, capsys):
        here, logs = folders

        def full(*args, **kwargs):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

        monkeypatch.setattr(zipfile.ZipFile, "writestr", full)
        assert os.strerror(errno.ENOSPC) in self._fails_with(capsys)
        assert not list(here.iterdir())
        assert not list(logs.glob("*.zip"))

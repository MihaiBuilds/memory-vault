"""
What a schedule may fire.

A schedule row is data, and data must never choose code. The operations are a
fixed name-to-function mapping in one file; the argument check is strict, and
the same check runs when a schedule is added and when it fires.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from memory_vault.scheduler import operations
from memory_vault.scheduler.operations import (
    InvalidArgumentsError,
    UnknownOperationError,
    validate_arguments,
)

SCHEDULER_DIR = Path(operations.__file__).resolve().parent
# The queries the scheduler runs live here, so the walk reads this file too.
MAINTENANCE_FILE = SCHEDULER_DIR.parent / "services" / "maintenance.py"


def _walked_files() -> list[Path]:
    return [*sorted(SCHEDULER_DIR.glob("*.py")), MAINTENANCE_FILE]


BANNED_MODULES = {
    "subprocess",
    "importlib",
    "socket",
    "urllib",
    "httpx",
    "requests",
    "pty",
    "ctypes",
    "multiprocessing",
}
BANNED_CALLS = {"eval", "exec", "compile", "getattr", "__import__"}
BANNED_ATTRS = {"system", "popen"}


# os.execv, execve, execvp, execvpe, execl, execle, execlp, execlpe: the exec
# family, but not a function that merely starts with "exec", like execute_query.
_EXEC_FAMILY = re.compile(r"^exec[vl]")


def _banned_attr(name: str) -> bool:
    return (
        name in BANNED_ATTRS
        or bool(_EXEC_FAMILY.match(name))
        or name.startswith(("spawn", "posix_spawn", "create_subprocess"))
        or name in {"fork", "forkpty"}
    )


def _offences(source: str, filename: str) -> list[str]:
    """Every way `source` could start a process, import by name or reach the network."""
    offences: list[str] = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if isinstance(node, ast.Import):
            modules = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module or ""]
        else:
            modules = []
        for module in modules:
            if module.split(".")[0] in BANNED_MODULES or module.startswith("memory_vault.mcp"):
                offences.append(f"{filename}: imports {module}")
        if isinstance(node, ast.ImportFrom):
            # `from os import system` hides the call behind a bare name.
            for alias in node.names:
                if _banned_attr(alias.name) or alias.name in BANNED_CALLS:
                    offences.append(f"{filename}: imports {alias.name} from {node.module}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in BANNED_CALLS or _banned_attr(node.func.id):
                offences.append(f"{filename}:{node.lineno}: calls {node.func.id}")
        if isinstance(node, ast.Attribute) and _banned_attr(node.attr):
            offences.append(f"{filename}:{node.lineno}: uses .{node.attr}")
    return offences


class TestTheBanTestCatchesWhatItShould:
    """The walk above is only worth something if it fails on the real thing."""

    @pytest.mark.parametrize(
        "source",
        [
            "import subprocess",
            "from subprocess import run",
            "import os\nos.system('id')",
            "from os import system\nsystem('id')",
            "from asyncio import create_subprocess_shell",
            "import asyncio\nasyncio.create_subprocess_exec('id')",
            "import os\nos.posix_spawn('a', [], {})",
            "import os\nos.spawnl(0, 'a')",
            "import os\nos.execvpe('a', [], {})",
            "import os\nos.execle('a', 'a', {})",
            "from os import execv\nexecv('a', [])",
            "import os\nos.fork()",
            "eval('1')",
            "exec('x=1')",
            "getattr(object, 'x')",
            "import importlib",
            "import urllib.request",
            "import multiprocessing",
            "from multiprocessing import Process",
            "import multiprocessing.pool",
            "from memory_vault.mcp import server",
            "import memory_vault.mcp.server",
        ],
    )
    def test_flags(self, source):
        assert _offences(source, "sample.py")

    def test_leaves_ordinary_code_alone(self):
        assert _offences("import asyncio\nimport logging\nasyncio.sleep(1)\n", "ok.py") == []


class TestTheMapping:
    def test_the_operations_are_exactly_these_two(self):
        assert set(operations.OPERATIONS) == {"purge-forgotten", "warm-index"}

    def test_each_name_maps_to_its_own_function(self):
        assert operations.OPERATIONS["purge-forgotten"].run is operations.run_purge_forgotten
        assert operations.OPERATIONS["warm-index"].run is operations.run_warm_index

    def test_the_source_has_no_way_to_run_something_else(self):
        """
        Walks every module of the package. A schedule row could not reach any
        of these today; the test is what stops a later edit from adding one.
        """
        offences: list[str] = []
        for path in _walked_files():
            offences += _offences(path.read_text(), path.name)

        assert offences == []

    def test_the_package_has_python_files_to_walk(self):
        """Guards the walk above against silently checking nothing."""
        names = {p.name for p in SCHEDULER_DIR.glob("*.py")}
        assert {"cron.py", "operations.py", "loop.py", "schedules.py"} <= names

    def test_the_walk_also_reads_the_file_that_holds_the_queries(self):
        walked = {p.name for p in _walked_files()}
        assert "maintenance.py" in walked
        assert MAINTENANCE_FILE.is_file()


class TestPurgeArguments:
    def test_no_arguments_means_the_default_age(self):
        assert validate_arguments("purge-forgotten", {}) == {"older_than_days": 30}

    @pytest.mark.parametrize("days", [7, 30, 3650])
    def test_ages_in_range_are_accepted(self, days):
        assert validate_arguments("purge-forgotten", {"older_than_days": days}) == {
            "older_than_days": days
        }

    @pytest.mark.parametrize(
        "days", [6, 0, -1, 3651, "30", True, False, 7.0, None, [7], {"a": 1}, 10**30]
    )
    def test_bad_ages_are_rejected(self, days):
        with pytest.raises(InvalidArgumentsError):
            validate_arguments("purge-forgotten", {"older_than_days": days})

    def test_unknown_keys_are_rejected(self):
        with pytest.raises(InvalidArgumentsError):
            validate_arguments("purge-forgotten", {"older_than_days": 30, "force": True})

    @pytest.mark.parametrize("arguments", [None, [], "x", 5])
    def test_arguments_must_be_an_object(self, arguments):
        with pytest.raises(InvalidArgumentsError):
            validate_arguments("purge-forgotten", arguments)


class TestWarmIndexArguments:
    def test_takes_no_arguments(self):
        assert validate_arguments("warm-index", {}) == {}

    def test_any_argument_is_rejected(self):
        with pytest.raises(InvalidArgumentsError):
            validate_arguments("warm-index", {"older_than_days": 30})


def test_unknown_operation_is_rejected():
    with pytest.raises(UnknownOperationError):
        validate_arguments("shell", {"command": "id"})


@pytest.mark.parametrize("name", ["__class__", "run_purge_forgotten", "OPERATIONS", "", None])
def test_names_are_looked_up_in_the_mapping_only(name):
    """A module attribute that happens to exist is still not an operation."""
    with pytest.raises(UnknownOperationError):
        validate_arguments(name, {})

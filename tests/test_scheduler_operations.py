"""
What a schedule may fire.

A schedule row is data, and data must never choose code. The operations are a
fixed name-to-function mapping in one file; the argument check is strict, and
the same check runs when a schedule is added and when it fires.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from memory_vault.scheduler import operations
from memory_vault.scheduler.operations import (
    InvalidArgumentsError,
    UnknownOperationError,
    validate_arguments,
)

SCHEDULER_DIR = Path(operations.__file__).resolve().parent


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
        banned_modules = {
            "subprocess",
            "importlib",
            "socket",
            "urllib",
            "httpx",
            "requests",
            "pty",
            "ctypes",
        }
        banned_calls = {"eval", "exec", "compile", "getattr", "__import__"}
        banned_attrs = {"system", "popen", "execv", "execve", "execvp", "execl", "execlp"}
        offences: list[str] = []

        for path in sorted(SCHEDULER_DIR.glob("*.py")):
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                else:
                    names = []
                for name in names:
                    if name.split(".")[0] in banned_modules:
                        offences.append(f"{path.name}: imports {name}")
                    if name.startswith("memory_vault.mcp"):
                        offences.append(f"{path.name}: imports {name}")
                if isinstance(node, ast.Call):
                    func = node.func
                    if isinstance(func, ast.Name) and func.id in banned_calls:
                        offences.append(f"{path.name}:{node.lineno}: calls {func.id}")
                    if isinstance(func, ast.Attribute):
                        if func.attr in banned_attrs or func.attr.startswith("create_subprocess"):
                            offences.append(f"{path.name}:{node.lineno}: calls .{func.attr}")
                if isinstance(node, ast.Attribute) and node.attr.startswith("create_subprocess"):
                    offences.append(f"{path.name}:{node.lineno}: uses .{node.attr}")

        assert offences == []

    def test_the_package_has_python_files_to_walk(self):
        """Guards the walk above against silently checking nothing."""
        names = {p.name for p in SCHEDULER_DIR.glob("*.py")}
        assert {"cron.py", "operations.py", "loop.py", "schedules.py"} <= names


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

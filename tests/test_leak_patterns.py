"""The leak gate's home-path pattern, checked the way the gate runs it.

`.github/workflows/leak-gate.yml` scans text with `grep -Eoi` once per pattern
line. This test does the same with the real pattern file, so the next pattern
change is checked too.

The samples are built from parts. A file in a pull request that held a whole
home path would fail the gate it is testing.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

PATTERNS = Path(__file__).resolve().parent.parent / ".github" / "leak-patterns.txt"

pytestmark = pytest.mark.skipif(shutil.which("grep") is None, reason="grep is not installed")

# A macOS home path, split so this file does not contain one whole.
HOME = "/" + "Users/alice" + "/notes.md"
# A web path that starts like one, split for the same reason.
URL_USERS = "/" + "users"


def _rules() -> list[str]:
    lines = PATTERNS.read_text(encoding="utf-8").splitlines()
    return [ln for ln in lines if not re.match(r"^\s*(#|$)", ln)]


def _grep(flags: str, rule: str, text: str) -> subprocess.CompletedProcess[str]:
    """Run grep with the rule in a file: Git Bash's grep drops backslashes from arguments."""
    with tempfile.TemporaryDirectory() as folder:
        rule_file = Path(folder) / "rule"
        rule_file.write_text(rule + "\n", encoding="utf-8", newline="\n")
        return subprocess.run(  # nosec B603 B607 — fixed argv, no shell, test-only
            ["grep", flags, "-f", rule_file.as_posix()],
            input=text,
            capture_output=True,
            text=True,
            timeout=30,
        )


def _hits(text: str) -> list[str]:
    """Everything the gate would report for `text`, one entry per match."""
    found: list[str] = []
    for rule in _rules():
        done = _grep("-Eoi", rule, text)
        assert done.returncode in (0, 1), f"grep rejected {rule!r}: {done.stderr}"
        found.extend(done.stdout.splitlines())
    return found


MUST_MATCH = {
    "start of line": HOME,
    "after a space": "see " + HOME,
    "in double quotes": '"' + HOME + '"',
    "in backticks": "`" + HOME + "`",
    "in parentheses": "(" + HOME + ")",
    "after an equals sign": "path=" + HOME,
    "after file://": "file://" + HOME,
    "after the plus of a diff line": "+" + HOME,
    "upper case": "/" + "USERS/alice/notes.md",
    "through Docker Desktop's mount": "/host_mnt" + HOME,
    "through the data volume": "/System/Volumes/Data" + HOME,
    "on another disk": "/Volumes/Backup" + HOME,
    "on a disk whose name has a space": "/Volumes/My Disk" + HOME,
    "a Windows home seen from WSL": "/mnt/c" + HOME,
    "climbing into it": ".." + HOME,
    "after an escaped newline": "line one\\n" + HOME,
    "after an escaped tab": "col\\t" + HOME,
    "after the -I compiler flag": "gcc -I" + HOME,
    "after the -L linker flag": "gcc -L" + HOME,
    "after a/ in git diff --no-index": "--- a" + HOME,
    "after b/ in git diff --no-index": "+++ b" + HOME,
    "after vscode://file": "vscode://file" + HOME,
    "after file://localhost": "file://localhost" + HOME,
}

MUST_NOT_MATCH = {
    "a typescript-eslint docs URL": "https://typescript-eslint.io" + URL_USERS + "/configs/",
    "a docs path": "https://example.com/docs" + URL_USERS + "/guide/",
    "a URL with a port": "https://example.com:8080" + URL_USERS + "/x/",
    "a GitHub path": "https://github.com/orgs" + URL_USERS + "/x/",
}


@pytest.mark.parametrize("sample", MUST_MATCH.values(), ids=MUST_MATCH.keys())
def test_a_real_home_path_is_caught(sample):
    assert _hits(sample), f"the gate would let this through: {sample!r}"


@pytest.mark.parametrize("sample", MUST_NOT_MATCH.values(), ids=MUST_NOT_MATCH.keys())
def test_a_url_is_not_mistaken_for_a_home_path(sample):
    assert _hits(sample) == []


def test_every_pattern_is_a_valid_regex_for_grep():
    for rule in _rules():
        done = _grep("-Eq", rule, "")
        assert done.returncode in (0, 1), f"invalid pattern {rule!r}"


def test_the_file_holds_six_patterns():
    # The gate prints "Loaded N pattern(s)."; a change here is deliberate.
    assert len(_rules()) == 6

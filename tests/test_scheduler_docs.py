"""
The documentation says what the code does.

Memory Vault used to say it runs no timer. It still runs none by default, but
the sentence is only true with a qualifier now, so every place that says it
has to carry the qualifier. And the README has to tell a user what they are
opting into before they start the scheduler.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
THIS_FILE = Path(__file__).resolve()


def _text_files():
    roots = [REPO / "src", REPO / "tests", REPO / "docs"]
    for root in roots:
        for path in root.rglob("*"):
            if path.suffix in {".py", ".md"} and path.resolve() != THIS_FILE:
                yield path
    yield REPO / "README.md"


def test_no_timer_claims_carry_the_opt_in_qualifier():
    unqualified = []
    for path in _text_files():
        text = re.sub(r"[\s#]+", " ", path.read_text(errors="ignore"))
        for match in re.finditer(r"no timer", text, flags=re.IGNORECASE):
            tail = text[match.end() : match.end() + 120]
            if "unless" not in tail.lower():
                unqualified.append(str(path.relative_to(REPO)))
    assert unqualified == []


def _section(text: str, heading: str) -> str:
    match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    assert match, f"README has no '## {heading}' section"
    return match.group(1)


class TestReadmeScheduling:
    def setup_method(self):
        self.section = _section((REPO / "README.md").read_text(), "Scheduling").lower()

    def test_says_it_is_off_unless_started(self):
        assert "memory-vault scheduler" in self.section
        assert "off" in self.section

    def test_says_utc_only(self):
        assert "utc" in self.section

    def test_lists_the_operations(self):
        assert "purge-forgotten" in self.section
        assert "warm-index" in self.section

    def test_states_the_seven_day_minimum(self):
        assert "7 days" in self.section

    def test_says_missed_runs_are_skipped(self):
        assert "skipped" in self.section
        assert "not caught up" in self.section

    def test_says_a_second_scheduler_exits(self):
        assert "second scheduler" in self.section

    def test_documents_the_cron_forms_that_are_not_accepted(self):
        for needle in ("5 fields", "`l`", "`#`", "`h`", "`r`"):
            assert needle in self.section
        assert "either" in self.section, "the day-of-month / day-of-week OR rule"


class TestThreatModel:
    def setup_method(self):
        self.text = (REPO / "docs" / "threat-model.md").read_text()
        self.lower = re.sub(r"\s+", " ", self.text.lower())

    def test_has_a_scheduler_section(self):
        assert re.search(r"^#+ .*scheduler", self.text, re.M | re.I)

    def test_says_what_the_scheduler_is_and_is_not(self):
        for needle in (
            "separate",
            "off unless",
            "command line",
            "same database credential",
            "forget",
        ):
            assert needle in self.lower, needle

    def test_the_deletion_line_mentions_the_scheduled_purge_and_its_minimum(self):
        start = self.text.index("**Deletion recovering storage.**")
        paragraph = self.text[start : self.text.index("\n\n", start)].lower()
        assert "scheduled" in paragraph
        assert "7 days" in paragraph


def _changelog_section(heading_start: str) -> str:
    text = (REPO / "CHANGELOG.md").read_text()
    start = text.index(heading_start)
    return text[start : text.index("\n## [", start + 1)]


def test_changelog_names_the_opt_in_scheduler():
    section = _changelog_section("## [1.8.0]")
    assert "scheduler" in section.lower()
    assert "### Added" in section
    assert "opt-in" in section.lower() or "off by default" in section.lower()


def test_changelog_explains_the_mcp_purge_change_and_the_upgrade():
    section = " ".join(_changelog_section("## [1.8.0]").split())
    assert "`purge_forgotten` no longer deletes anything" in section
    assert "`purged` or `remaining`" in section
    assert "memory-vault purge-forgotten --older-than <days>" in section
    assert "`010_schedules.sql` runs on its own when the Docker image starts" in section
    assert "run `memory-vault migrate`" in section
    assert "127.0.0.1:5432" in section
    assert "Manual purges over the CLI and MCP are unchanged" not in section


def test_the_old_changelog_history_is_left_alone():
    text = (REPO / "CHANGELOG.md").read_text()
    assert "Memory Vault runs no timer, so nothing" in text


def test_croniter_and_what_it_pulls_in_are_pinned_to_a_range():
    """
    croniter declares python-dateutil with no bound, and dateutil 4 pulls in
    tzdata. A bound on each keeps a surprise major release out of an install.
    """
    text = (REPO / "pyproject.toml").read_text()
    for requirement in ('"croniter>=7.0.0,<8"', '"python-dateutil>=4.0.0,<5"', '"tzdata>=2026.6"'):
        assert requirement in text, requirement


class TestFollowUpDocs:
    """What the scheduler follow-ups and the MCP purge change has to be said in plain words."""

    def setup_method(self):
        self.readme = (REPO / "README.md").read_text()
        self.scheduling = _section(self.readme, "Scheduling").lower()
        self.threat = re.sub(r"\s+", " ", (REPO / "docs" / "threat-model.md").read_text().lower())

    def test_both_places_say_what_debug_logging_does(self):
        for text in (re.sub(r"\s+", " ", self.scheduling), self.threat):
            assert "log_level=debug" in text
            assert "tracebacks" in text
            assert "unredacted" in text
            assert "info" in text

    def test_the_readme_says_what_a_timed_out_purge_does(self):
        text = re.sub(r"\s+", " ", self.scheduling)
        assert "10 minutes" in text
        assert "rolls back completely" in text
        assert "fails again" in text
        assert "schedule list" in text

    def test_the_readme_says_an_ignored_option_means_no_timeout(self):
        text = re.sub(r"\s+", " ", self.scheduling).lower()
        assert "if pgbouncer ignores the parameter, the scheduler has no statement timeout" in text

    def test_the_readme_says_pgbouncer_rejects_the_option(self):
        text = re.sub(r"\s+", " ", self.scheduling)
        assert "pgbouncer" in text
        assert "options" in text
        assert "directly" in text

    def test_the_readme_says_the_mcp_purge_deletes_nothing(self):
        text = re.sub(r"\s+", " ", self.readme)
        assert "`purge_forgotten` deletes nothing" in text
        assert "there is no command to restore a forgotten memory" in text
        assert "docker compose exec app memory-vault purge-forgotten --older-than <days>" in text
        assert "blocking `memory-vault purge-forgotten`" in text

    def test_the_docs_say_list_memories_can_show_forgotten_text(self):
        readme = re.sub(r"\s+", " ", self.readme)
        assert "no command to list forgotten memories" not in self.threat
        assert "`list_memories`" in self.threat
        assert "`include_forgotten`" in self.threat
        assert readme.count("over MCP with `list_memories`") == 2

    def test_no_text_still_says_mcp_can_purge(self):
        for name in ("README.md", "docs/threat-model.md"):
            text = re.sub(r"\s+", " ", (REPO / name).read_text())
            assert "and the MCP tool are unchanged" not in text
            assert "Permanently delete memories forgotten more than N days ago |" not in text
            assert "immediate `forget` and `purge_forgotten`" not in text

    def test_the_threat_model_names_what_an_agent_can_still_do(self):
        assert "no mcp tool deletes a memory for good" in self.threat
        assert "purge-forgotten --older-than 0" in self.threat
        assert "which memories match" in self.threat
        assert "guidance, not a control" in self.threat

    def test_the_threat_model_says_the_database_port_is_loopback_only(self):
        assert "127.0.0.1:5432" in self.threat
        assert "28.0.0" in self.threat
        assert "28.3.3" in self.threat
        assert "cve-2025-54388" in self.threat

    def test_the_readme_database_port_text_no_longer_says_expose_it(self):
        assert "make sure port 5432 is exposed" not in self.readme
        assert "127.0.0.1:5432" in self.readme

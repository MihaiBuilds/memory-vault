"""
Setup, backup and the docs that describe them.

The compose file and the README promise things a user acts on without
reading any code: that a restore keeps the vector index, that Memory Vault
comes back after a reboot, that the quick-start commands run as written. These
tests pin the parts of those promises that live in text and settings. The
commands themselves are run end to end against throwaway containers by hand,
not here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
README = (REPO / "README.md").read_text()
THREAT_MODEL = (REPO / "docs" / "threat-model.md").read_text()
COMPOSE_TEXT = (REPO / "docker-compose.yml").read_text()
COMPOSE = yaml.safe_load(COMPOSE_TEXT)

_UNITS = {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def _bytes(value) -> int:
    """'1GB', '1536m', '2gb' or a plain number of bytes, as bytes."""
    if isinstance(value, int):
        return value
    match = re.fullmatch(r"\s*(\d+)\s*([bkmg]?)b?\s*", str(value).lower())
    assert match, f"cannot read a size from {value!r}"
    return int(match.group(1)) * _UNITS[match.group(2) or "b"]


def _section(text: str, heading: str, level: int = 2) -> str:
    """The text under a heading, up to the next heading of the same or a higher level.

    Lines inside code fences are never headings: a shell comment starts with `#`.
    """
    lines = text.splitlines(keepends=True)
    found = False
    fenced = False
    body: list[str] = []
    for line in lines:
        if line.startswith("```"):
            fenced = not fenced
        if not fenced and re.match(rf"#{{1,{level}}} ", line):
            if found:
                break
            if line.rstrip("\n") == "#" * level + " " + heading:
                found = True
                continue
        if found:
            body.append(line)
    assert found, f"no '{heading}' section"
    return "".join(body)


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


# ---------------------------------------------------------------------------
# docker-compose.yml
# ---------------------------------------------------------------------------


class TestDatabaseSharedMemory:
    """Postgres builds the vector index in parallel from maintenance_work_mem."""

    def _maintenance_work_mem(self) -> int:
        command = COMPOSE["services"]["db"]["command"]
        setting = next(c for c in command if c.startswith("maintenance_work_mem="))
        return _bytes(setting.split("=", 1)[1])

    def test_the_db_container_has_more_shared_memory_than_maintenance_work_mem(self):
        shm = COMPOSE["services"]["db"].get("shm_size")
        assert shm is not None, "db has Docker's 64 MB of shared memory"
        assert _bytes(shm) > self._maintenance_work_mem()

    def test_the_compose_file_explains_the_pairing(self):
        db = COMPOSE_TEXT[COMPOSE_TEXT.index("  db:") : COMPOSE_TEXT.index("  app:")]
        assert "shm_size" in db
        comment = "\n".join(line for line in db.splitlines() if line.strip().startswith("#"))
        assert "maintenance_work_mem" in comment


class TestRestartPolicy:
    @pytest.mark.parametrize("service", ["db", "app", "scheduler"])
    def test_the_service_comes_back_after_a_reboot(self, service):
        assert COMPOSE["services"][service].get("restart") == "unless-stopped"

    def test_the_app_still_waits_for_a_healthy_database_on_up(self):
        assert COMPOSE["services"]["app"]["depends_on"]["db"]["condition"] == "service_healthy"

    def test_the_comment_says_a_restart_does_not_wait_for_the_database(self):
        """After a reboot Docker starts containers without depends_on."""
        app = COMPOSE_TEXT[COMPOSE_TEXT.index("  app:") : COMPOSE_TEXT.index("  scheduler:")]
        comment = _flat(" ".join(ln for ln in app.splitlines() if ln.strip().startswith("#")))
        assert "restart" in comment.lower()
        assert "depends_on" in comment


# ---------------------------------------------------------------------------
# README: quick start, backup, performance
# ---------------------------------------------------------------------------


class TestQuickStart:
    def _quick_start(self) -> str:
        return _section(README, "Quick Start (Docker)")

    def test_the_ingest_example_does_not_use_a_host_path_inside_the_container(self):
        text = self._quick_start()
        assert "/path/to/file.md" not in text
        assert "docker compose exec app memory-vault ingest" not in text

    def test_the_ingest_example_uploads_through_the_api_with_a_token(self):
        text = self._quick_start()
        assert "token create" in text
        assert "/api/ingest/file" in text
        assert "-F" in text

    def test_it_says_why_a_host_path_does_not_work(self):
        text = _flat(self._quick_start())
        assert "inside the container" in text


class TestBackupAndRestore:
    @pytest.fixture(scope="class")
    def section(self) -> str:
        return _section(README, "Backup and restore")

    def test_the_dump_uses_the_custom_format_through_the_compose_service(self, section):
        assert "docker compose exec -T db pg_dump -U memory_vault -Fc memory_vault" in section

    def test_the_restore_goes_into_an_empty_database(self, section):
        assert "pg_restore" in section
        assert "CREATE DATABASE" in section or "createdb" in section
        assert "empty" in section.lower()

    def test_the_database_is_started_with_wait_so_the_restore_can_connect(self, section):
        assert "docker compose up -d --wait db" in section
        assert "docker compose up -d db" not in section

    def test_the_wait_and_the_restore_are_in_one_block(self, section):
        blocks = re.findall(r"```bash\n(.*?)```", section, re.S)
        block = next(b for b in blocks if "up -d --wait db" in b)
        assert "pg_restore" in block
        assert block.index("--wait db") < block.index("pg_restore")

    def test_the_app_is_started_in_its_own_block_after_the_check(self, section):
        blocks = re.findall(r"```bash\n(.*?)```", section, re.S)
        check = next(i for i, b in enumerate(blocks) if "chunks_embedding_idx'" in b)
        start = next(i for i, b in enumerate(blocks) if b.strip() == "docker compose up -d")
        assert start > check
        assert "pg_restore" not in blocks[start]

    def test_it_says_the_app_is_started_only_when_the_result_is_right(self, section):
        text = _flat(section)
        assert "only when the result is right" in text
        assert "fills an empty database" in text

    def test_it_says_which_errors_can_be_ignored(self, section):
        text = _flat(section)
        assert 'role "memory_vault_app" does not exist' in text

    def test_it_checks_that_the_vector_index_is_back(self, section):
        assert "chunks_embedding_idx" in section

    def test_it_warns_against_restoring_into_a_database_the_app_has_started_on(self, section):
        text = _flat(section).lower()
        assert "already started" in text or "already run" in text

    def test_the_dump_is_not_written_by_a_terminal_that_adds_line_endings(self, section):
        """`-T` keeps docker from adding carriage returns to the binary dump."""
        assert "exec -T" in section


class TestPerformanceTuning:
    @pytest.fixture(scope="class")
    def section(self) -> str:
        return _section(README, "Performance Tuning")

    def test_it_no_longer_claims_there_is_no_downside(self, section):
        assert "no downside" not in section.lower()

    def test_raising_the_setting_says_to_raise_the_shared_memory_too(self, section):
        assert "shm_size" in section
        assert "maintenance_work_mem=2GB" in section

    def test_the_2gb_example_has_a_matching_shm_size(self, section):
        match = re.search(r"^\s*shm_size:\s*(\S+)\s*$", section, re.M)
        assert match, "the 2 GB example has no shm_size line"
        assert _bytes(match.group(1)) > _bytes("2gb")


class TestAutomaticRestart:
    def test_the_readme_says_how_to_turn_it_off(self):
        text = _flat(README)
        assert "restart: unless-stopped" in text
        assert "docker update --restart=no" in text
        assert "docker compose stop" in text


class TestRenamingASpaceWithABrokenName:
    def test_the_readme_shows_the_sql(self):
        text = README
        assert "UPDATE memory_spaces SET name" in text
        assert "E'work\\n'" in text
        assert "docker compose exec db psql" in text


# ---------------------------------------------------------------------------
# README: dashboard and chat match the pages
# ---------------------------------------------------------------------------


class TestDashboardSection:
    @pytest.fixture(scope="class")
    def section(self) -> str:
        return _section(README, "Dashboard")

    def test_search_does_not_claim_expandable_hits(self, section):
        assert "expandable" not in section

    def test_browse_says_forget_and_that_it_is_hidden_not_erased(self, section):
        text = _flat(section)
        assert "two-step inline delete" not in text
        assert "two-step inline forget" in text
        assert "hidden, not erased" in text

    def test_the_purge_command_is_shown_in_its_docker_form_with_the_30_day_default(self, section):
        text = _flat(section)
        assert "docker compose exec app memory-vault purge-forgotten" in text
        assert "30 or more days ago" in text


class TestChatSection:
    @pytest.fixture(scope="class")
    def section(self) -> str:
        return _section(README, "Local LLM Chat")

    def test_the_settings_button_has_no_gear(self, section):
        assert "⚙" not in section

    def test_sources_are_behind_a_show_link_with_a_preview_on_hover(self, section):
        text = _flat(section)
        assert "content previews" not in text
        assert "show" in text

    def test_earlier_turns_go_to_the_model_oldest_dropped_first(self, section):
        text = _flat(section)
        assert "earlier turns" in text
        assert "oldest" in text


class TestLimitations:
    @pytest.fixture(scope="class")
    def section(self) -> str:
        return _flat(_section(README, "Limitations"))

    def test_it_says_the_model_reads_about_the_first_240_words(self, section):
        assert "240 words" in section

    def test_it_says_reimporting_a_changed_file_keeps_the_old_parts(self, section):
        assert "changed file" in section
        assert "old parts" in section


# ---------------------------------------------------------------------------
# docs/threat-model.md
# ---------------------------------------------------------------------------


class TestLeastPrivilegeSection:
    @pytest.fixture(scope="class")
    def section(self) -> str:
        return _section(THREAT_MODEL, "Least-privilege database roles", level=3)

    def test_it_no_longer_says_tables_carry_default_privileges_without_a_condition(self, section):
        text = _flat(section)
        assert "Tables it creates carry default privileges" not in text

    def test_the_split_is_for_an_install_that_has_already_started_once(self, section):
        text = _flat(section).lower()
        assert "started once" in text
        assert "single user" in text or "single-role" in text or "single database user" in text

    def test_it_gives_the_one_time_ownership_step(self, section):
        assert "OWNER TO memory_vault_migrate" in section
        assert "ALTER DEFAULT PRIVILEGES FOR ROLE memory_vault_migrate" in section

    def test_the_readonly_role_needs_a_grant_on_sequences_for_pg_dump(self, section):
        assert "GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO memory_vault_readonly" in section
        assert "pg_dump" in section

    def test_it_says_the_readonly_role_reads_token_hashes_names_and_the_query_log(self, section):
        text = _flat(section)
        assert "token hashes" in text
        assert "query_log" in text

    def test_a_step_after_pointing_the_app_changes_the_first_users_password(self, section):
        flat = _flat(section)
        assert "\\password memory_vault" in section
        assert flat.index("\\password memory_vault") > flat.index(
            "DB_MIGRATION_USER: memory_vault_migrate"
        )

    def test_it_says_postgres_password_only_counts_when_the_database_is_first_created(
        self, section
    ):
        text = _flat(section)
        assert "POSTGRES_PASSWORD" in text
        assert "first created" in text

    def test_the_login_roles_are_not_created_on_an_empty_database(self, section):
        text = _flat(section).lower()
        assert "empty database" in text


class TestPentestCommand:
    @pytest.fixture(scope="class")
    def section(self) -> str:
        return _section(THREAT_MODEL, "Verifying the posture")

    def test_the_token_is_captured_without_the_other_lines(self, section):
        assert "exec -T app memory-vault token create pentest" in section
        assert "awk" in section

    def test_the_command_runs_in_the_container_not_on_the_host(self, section):
        for line in section.splitlines():
            if "memory-vault token" in line:
                assert "docker compose exec" in line, line

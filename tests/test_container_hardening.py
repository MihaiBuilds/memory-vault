"""
Container hardening properties.

These assert the shape of the Dockerfiles and the shipped compose file rather
than a running container — the runtime behaviour is verified by actually
booting the image, which does not belong in the unit suite. What these catch is
the silent regression: someone re-adds a `chown` after the user switch, moves
the model download back before it (which quietly doubles the image's model
layer), or drops the read_only flag while debugging, and nothing else notices.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
DOCKERFILES = ["Dockerfile", "Dockerfile.mcp"]
MODEL_DOWNLOAD = "services.embedding import _get_model; _get_model()"


def _lines(name: str) -> list[str]:
    return (REPO / name).read_text().splitlines()


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
def test_image_switches_to_a_non_root_user(dockerfile):
    directives = [ln.strip() for ln in _lines(dockerfile) if ln.strip().startswith("USER ")]
    assert directives, f"{dockerfile} must switch to a non-root USER"
    assert not directives[-1].split()[1].startswith("root"), f"{dockerfile} ends up running as root"


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
def test_no_ownership_fixups_after_the_user_switch(dockerfile):
    """
    Running a step as the non-root user is fine and often desirable — the model
    download does it so the files land already owned, instead of being rewritten
    into a second ~92MB layer by a later `chown -R`.

    What must NOT appear after the switch is another ownership fixup: at that
    point the build has no privileges to change ownership, so it either fails or
    silently does nothing.
    """
    lines = [ln.strip() for ln in _lines(dockerfile)]
    user_at = max(i for i, ln in enumerate(lines) if ln.startswith("USER "))
    offenders = [ln for ln in lines[user_at + 1 :] if "chown" in ln or ln.startswith("RUN useradd")]
    assert offenders == [], f"{dockerfile} changes ownership after USER: {offenders}"


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
def test_model_is_downloaded_after_the_user_switch(dockerfile):
    """
    Ordering is a size property, not just a permissions one. Downloading the
    model before `chown -R` stores the whole cache twice — once as root, once
    re-owned — which cost ~92MB until it was measured.
    """
    lines = [ln.strip() for ln in _lines(dockerfile)]
    user_at = max(i for i, ln in enumerate(lines) if ln.startswith("USER "))
    model_at = max(i for i, ln in enumerate(lines) if MODEL_DOWNLOAD in ln)
    assert model_at > user_at, (
        f"{dockerfile} downloads the model before USER, duplicating the cache layer"
    )


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
def test_model_cache_is_redirected_off_root_home(dockerfile):
    """
    HF_HOME defaults to /root/.cache, which a non-root user can neither read
    nor write. Without redirecting it the image starts and then fails on the
    first embedding call.
    """
    # Directives only — the comment above HF_HOME names /root/.cache to explain
    # what is being avoided, and matching prose would fail on the explanation
    # rather than on the configuration.
    directives = [
        ln.strip() for ln in _lines(dockerfile) if not ln.strip().startswith("#") and ln.strip()
    ]
    body = "\n".join(directives)
    assert "HF_HOME=" in body, f"{dockerfile} must set HF_HOME"
    assert "/root/.cache" not in body, f"{dockerfile} still points a cache at /root"


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
def test_embedding_model_is_baked_in_at_build_time(dockerfile):
    """
    Without this the first request after every start downloads the model —
    which fails outright on a read-only root filesystem, and otherwise puts a
    network fetch in the path of the user's first query.
    """
    build_steps = [ln for ln in _lines(dockerfile) if ln.strip().startswith("RUN ")]
    assert any(MODEL_DOWNLOAD in ln for ln in build_steps), (
        f"{dockerfile} must download the embedding model in a RUN step at build time"
    )


MEMORY_VAULT_IMAGE = "ghcr.io/mihaibuilds/memory-vault"


def _compose() -> dict:
    return yaml.safe_load((REPO / "docker-compose.yml").read_text())


def _memory_vault_services() -> dict[str, dict]:
    """
    Every compose service that runs the Memory Vault image, picked by image
    rather than by a list of names. A service added later on the same image is
    covered without anyone remembering to extend a list. `db` runs the upstream
    Postgres image and is left as it is: a read-only root filesystem would
    break it.
    """
    return {
        name: service
        for name, service in _compose()["services"].items()
        if str(service.get("image", "")).split(":")[0] == MEMORY_VAULT_IMAGE
    }


@pytest.fixture(params=sorted(_memory_vault_services()))
def mv_service(request):
    return _memory_vault_services()[request.param]


def test_the_services_picked_by_image_include_app_and_scheduler():
    assert {"app", "scheduler"} <= set(_memory_vault_services())
    assert "db" not in _memory_vault_services()


class TestComposeHardening:
    def test_root_filesystem_is_read_only(self, mv_service):
        assert mv_service.get("read_only") is True

    def test_all_capabilities_are_dropped(self, mv_service):
        assert mv_service.get("cap_drop") == ["ALL"]

    def test_privilege_escalation_is_blocked(self, mv_service):
        assert "no-new-privileges:true" in (mv_service.get("security_opt") or [])

    def test_tmp_is_writable_for_streamed_uploads(self, mv_service):
        """
        File ingestion streams to a tempfile. With a read-only rootfs and no
        tmpfs, upload returns 500 while everything else keeps working — the
        kind of partial break that survives a smoke test.
        """
        tmpfs = mv_service.get("tmpfs") or []
        assert any(entry.split(":")[0] == "/tmp" for entry in tmpfs), (
            "read_only rootfs requires a tmpfs at /tmp or file upload breaks"
        )

    def test_logs_still_have_a_writable_destination(self, mv_service):
        volumes = mv_service.get("volumes") or []
        assert any("/var/log/memory-vault" in v for v in volumes)


class TestSchedulerService:
    """
    The scheduler is opt-in and must not inherit what makes `app` an API.
    It would otherwise run migrations, open a port and answer to a health
    probe meant for a different process.
    """

    @pytest.fixture
    def scheduler(self):
        return _compose()["services"]["scheduler"]

    def test_it_only_starts_when_the_profile_is_asked_for(self, scheduler):
        assert scheduler.get("profiles") == ["scheduler"]

    def test_its_entrypoint_is_the_scheduler_command_not_the_start_script(self, scheduler):
        assert scheduler.get("entrypoint") == ["memory-vault", "scheduler"]

    def test_it_publishes_no_ports(self, scheduler):
        assert "ports" not in scheduler

    def test_it_does_not_inherit_the_api_health_probe(self, scheduler):
        """The image's HEALTHCHECK curls the API port, which this process does not open."""
        healthcheck = scheduler.get("healthcheck")
        assert healthcheck, "the image's API healthcheck would mark it unhealthy"
        assert healthcheck.get("disable") is True or healthcheck.get("test")

    def test_it_has_no_api_settings(self, scheduler):
        env = scheduler.get("environment") or {}
        assert [k for k in env if k.startswith("API_")] == []

    def test_it_writes_its_own_log_file(self, scheduler):
        """Two processes rotating one file would interleave and lose lines."""
        log_file = (scheduler.get("environment") or {}).get("LOG_FILE", "")
        assert log_file.startswith("/var/log/memory-vault/")
        assert log_file != "/var/log/memory-vault/app.jsonl"

    def test_it_has_no_migration_credential(self, scheduler):
        env = scheduler.get("environment") or {}
        assert "DB_MIGRATION_USER" not in env
        assert "DB_MIGRATION_PASSWORD" not in env

    def test_it_has_no_commented_out_migration_credential_either(self):
        """Uncommenting the app's example block must not hand the scheduler DDL rights."""
        text = (REPO / "docker-compose.yml").read_text()
        start = text.index("  scheduler:")
        end = text.index("\nvolumes:", start)
        assert "DB_MIGRATION" not in text[start:end]

    def test_it_waits_for_a_healthy_app_so_migrations_have_run(self, scheduler):
        assert scheduler["depends_on"]["app"]["condition"] == "service_healthy"

    def test_it_restarts_after_it_exits_non_zero(self, scheduler):
        """Losing the lock connection exits non-zero; this is what starts it again."""
        assert scheduler.get("restart") in {"unless-stopped", "always", "on-failure"}

    def test_it_shares_the_apps_database_settings_by_anchor(self, scheduler):
        """
        If an operator moves `app` to a least-privilege login by editing its
        DB_USER, the scheduler must follow. Two hand-copied blocks let it stay
        on the bootstrap user, which owns the database.
        """
        text = (REPO / "docker-compose.yml").read_text()
        assert text.count("&db-env") == 1
        assert text.count("*db-env") == 2, "both app and scheduler must merge the shared block"

        services = _compose()["services"]
        for key in ("DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD"):
            assert scheduler["environment"][key] == services["app"]["environment"][key]

    def test_the_shared_block_holds_no_migration_credential(self):
        """The app's commented-out migration example must stay out of anything shared."""
        text = (REPO / "docker-compose.yml").read_text()
        start = text.index("x-db-env:")
        end = text.index("services:")
        assert "DB_MIGRATION" not in text[start:end]

    def test_it_runs_the_same_image_tag_as_the_app(self, scheduler):
        assert scheduler["image"] == _compose()["services"]["app"]["image"]


# ---------------------------------------------------------------------------
# The database port
# ---------------------------------------------------------------------------

_ALL_INTERFACES = {"", "0.0.0.0", "::", "[::]"}  # nosec B104 - strings the check looks for


def _host_ip_of(port: object) -> str:
    """The host address a compose `ports:` entry binds, or "" when it names none.

    Handles the short syntax (`"HOST_IP:HOST:CONTAINER/proto"`, an IPv6 address
    in brackets, or just a container port) and the long syntax (`host_ip:` key).
    """
    if isinstance(port, dict):
        return str(port.get("host_ip") or "")
    text = str(port).split("/")[0]
    if text.startswith("["):
        return text[: text.index("]") + 1]
    parts = text.split(":")
    if len(parts) < 3:
        return ""  # no host address: Docker listens on every interface
    return ":".join(parts[:-2])


def _binds_all_interfaces(port: object) -> bool:
    return _host_ip_of(port) in _ALL_INTERFACES


class TestTheDatabasePortChecker:
    """The check below is only worth something if it fails on every bad form."""

    @pytest.mark.parametrize(
        "port",
        [
            "5432:5432",
            "5432",
            5432,
            "0.0.0.0:5432:5432",  # nosec B104
            ":::5432:5432",
            "[::]:5432:5432",
            "5432:5432/tcp",
            {"target": 5432, "published": 5432},
            {"target": 5432, "published": 5432, "host_ip": "0.0.0.0"},  # nosec B104
            {"target": 5432, "published": 5432, "host_ip": "::"},
            {"target": 5432, "published": 5432, "host_ip": "[::]"},
        ],
    )
    def test_it_flags_a_port_on_every_interface(self, port):
        assert _binds_all_interfaces(port)

    @pytest.mark.parametrize(
        "port",
        [
            "127.0.0.1:5432:5432",
            "127.0.0.1:5432:5432/tcp",
            "[::1]:5432:5432",
            "::1:5432:5432",
            {"target": 5432, "published": 5432, "host_ip": "127.0.0.1"},
            {"target": 5432, "published": 5432, "host_ip": "::1"},
        ],
    )
    def test_it_accepts_a_loopback_port(self, port):
        assert not _binds_all_interfaces(port)


class TestTheDatabasePort:
    def test_no_database_port_binds_every_interface(self):
        ports = _compose()["services"]["db"].get("ports") or []

        offenders = [p for p in ports if _binds_all_interfaces(p)]
        assert offenders == [], f"the db service publishes on every interface: {offenders}"

    def test_the_default_still_publishes_it_on_this_machine(self):
        """The host-side MCP setup in the README and the contributor setup use 127.0.0.1:5432."""
        ports = _compose()["services"]["db"].get("ports") or []

        assert "127.0.0.1:5432:5432" in ports


# ---------------------------------------------------------------------------
# The import check inside the images
# ---------------------------------------------------------------------------

API_IMPORTS = [
    "memory_vault.api.app",
    "memory_vault.mcp.server",
    "memory_vault.cli",
    "memory_vault.scheduler.loop",
    "memory_vault.api.server",
]
MCP_IMPORTS = ["memory_vault.mcp.server"]
SPACY_CHECK = "assert m._get_nlp() is not None"


def _import_check_step(dockerfile: str) -> str:
    """The one RUN instruction (continuations joined) that runs the import check."""
    text = (REPO / dockerfile).read_text().replace("\\\n", " ")
    steps = [ln for ln in text.splitlines() if ln.startswith("RUN ") and "python -I -c" in ln]
    assert len(steps) == 1, f"{dockerfile} should have exactly one import-check step"
    return steps[0]


@pytest.mark.parametrize(
    ("dockerfile", "imports"),
    [("Dockerfile", API_IMPORTS), ("Dockerfile.mcp", MCP_IMPORTS)],
)
class TestTheImportCheck:
    def test_it_runs_after_the_user_switch(self, dockerfile, imports):
        lines = [ln.strip() for ln in _lines(dockerfile)]
        user_at = max(i for i, ln in enumerate(lines) if ln.startswith("USER "))
        step_at = next(i for i, ln in enumerate(lines) if "python -I -c" in ln)
        assert step_at > user_at

    def test_each_import_is_its_own_isolated_command(self, dockerfile, imports):
        step = _import_check_step(dockerfile)
        for module in imports:
            assert f'python -I -c "import {module}"' in step, module

    def test_a_failure_fails_the_build(self, dockerfile, imports):
        assert "set -e" in _import_check_step(dockerfile)

    def test_it_prints_what_was_installed(self, dockerfile, imports):
        assert "pip freeze" in _import_check_step(dockerfile)

    def test_it_asserts_the_spacy_model_loaded(self, dockerfile, imports):
        step = _import_check_step(dockerfile)
        assert SPACY_CHECK in step
        assert "memory_vault.extraction.spacy_extractor" in step

    def test_the_log_file_is_a_throwaway_set_for_this_step_only(self, dockerfile, imports):
        step = _import_check_step(dockerfile)
        text = (REPO / dockerfile).read_text()
        assert "LOG_FILE=/tmp/" in step
        assert "rm -f /tmp/" in step, "the throwaway file is deleted in the same step"
        # Never in the image's environment: the running container logs where it did.
        assert not any(
            ln.strip().startswith("ENV") and "LOG_FILE" in ln for ln in text.splitlines()
        )
        assert "ENV LOG_FILE" not in text.replace("\\\n", " ")

    def test_it_changes_no_ownership(self, dockerfile, imports):
        assert "chown" not in _import_check_step(dockerfile)

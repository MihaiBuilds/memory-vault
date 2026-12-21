"""Version-reporting agreement.

Every surface that reports a Memory Vault version must agree with the
canonical installed-package version. Regression guard for #97.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from memory_vault import __version__

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_installed_version_is_a_real_semver_string():
    """__version__ resolves via importlib.metadata rather than falling back to 'unknown'."""
    assert __version__ != "unknown", (
        "memory_vault.__version__ resolved to 'unknown' — the package is not installed "
        "in the test environment; run `pip install -e .` first."
    )
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:[.\-+].+)?", __version__), (
        f"__version__ {__version__!r} is not a semver-shaped string"
    )


def test_pyproject_version_matches_installed():
    """pyproject.toml is the source of truth — importlib.metadata must reflect it."""
    text = (REPO_ROOT / "pyproject.toml").read_text()
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    assert match is not None, "pyproject.toml has no version line"
    assert match.group(1) == __version__


def _compose_image_tags(text: str) -> list[str]:
    """The tag of every `ghcr.io/mihaibuilds/memory-vault:` image line, in file order."""
    return re.findall(r"ghcr\.io/mihaibuilds/memory-vault:([^\s]+)", text)


def test_docker_compose_app_image_tag_matches_installed():
    text = (REPO_ROOT / "docker-compose.yml").read_text()
    tags = _compose_image_tags(text)
    assert tags, "docker-compose.yml has no memory-vault image reference"
    assert tags[0] == __version__


def test_docker_compose_every_image_tag_matches_installed():
    """The `scheduler` service runs the same image as `app`, so both lines move together."""
    text = (REPO_ROOT / "docker-compose.yml").read_text()
    tags = _compose_image_tags(text)
    assert len(tags) >= 2, f"expected the app and scheduler image lines, found {tags}"
    assert set(tags) == {__version__}, f"image tags {tags} must all be {__version__}"


class TestTheComposeCheckSeesTheSchedulerLine:
    """A check that reads only the first image line would pass these."""

    SAMPLE = (
        "services:\n"
        "  app:\n    image: ghcr.io/mihaibuilds/memory-vault:{app}\n"
        "  scheduler:\n    image: ghcr.io/mihaibuilds/memory-vault:{scheduler}\n"
    )

    def test_it_reads_both_lines(self):
        text = self.SAMPLE.format(app="1.8.0", scheduler="1.7.0")

        assert _compose_image_tags(text) == ["1.8.0", "1.7.0"]

    def test_only_the_scheduler_line_differing_is_a_mismatch(self):
        text = self.SAMPLE.format(app=__version__, scheduler="0.0.1")

        assert _compose_image_tags(text)[0] == __version__, "the first line alone would pass"
        assert set(_compose_image_tags(text)) != {__version__}, "the full check must fail"


def test_server_json_version_matches_installed():
    data = json.loads((REPO_ROOT / "server.json").read_text())
    assert data["version"] == __version__


def test_server_json_mcp_image_tag_matches_installed():
    data = json.loads((REPO_ROOT / "server.json").read_text())
    identifier = data["packages"][0]["identifier"]
    assert identifier.endswith(f":{__version__}"), (
        f"server.json packages[0].identifier is {identifier!r}, expected suffix :{__version__}"
    )


def test_fastapi_openapi_version_matches_installed(app):
    """The FastAPI app's OpenAPI-reported version is the runtime surface users hit at /openapi.json."""
    assert app.version == __version__


@pytest.mark.asyncio
async def test_health_endpoint_reports_installed_version(client):
    """/api/health returns version=__version__ — the endpoint most-often scraped by monitors."""
    response = await client.get("/api/health")
    body = response.json()
    assert body["version"] == __version__


def test_diagnose_read_version_matches_installed():
    """The diagnose bundle's manifest reports the real version, not 'unknown'."""
    from memory_vault.diagnose import _read_version

    assert _read_version() == __version__


def test_mcp_server_reports_installed_version():
    """
    The version an MCP client sees in `initialize` — the name and version a
    client shows in its server list.

    This surface was missing from this file, and consequently shipped an empty
    version from at least v1.4.0: `MCPServer` defaults `version` to `""`, and
    nothing passed one. Confirmed on both the published Docker image and a
    plain pip install, so it was the code path rather than packaging.
    """
    from memory_vault.mcp.server import mcp

    assert mcp.version == __version__, (
        f"MCP clients would show version {mcp.version!r}; expected {__version__!r}"
    )

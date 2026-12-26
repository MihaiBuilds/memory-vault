"""Over HTTP, MCP serves the tools only; the two resources are served over stdio."""

from __future__ import annotations

from pathlib import Path

import pytest

from memory_vault.mcp import http_transport, server

ROOT = Path(__file__).resolve().parent.parent
SENTENCE = (
    "Over HTTP, only the tools are available. The two resources are served over stdio; "
    "`memory_status` gives the counts on both."
)


@pytest.mark.parametrize("name", ["README.md", "ARCHITECTURE.md"])
def test_the_documents_say_so(name):
    assert SENTENCE in " ".join((ROOT / name).read_text(encoding="utf-8").split())


async def test_stdio_has_two_resources():
    listed = await server.mcp.list_resources()

    assert sorted(str(r.uri) for r in listed) == ["memory://spaces", "memory://stats"]


async def test_http_has_the_seven_tools_and_no_resource(monkeypatch):
    built = []
    real = server._MemoryVaultServer.streamable_http_app

    def keep(self, *args, **kwargs):
        built.append(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(server._MemoryVaultServer, "streamable_http_app", keep)
    monkeypatch.setenv("MCP_HTTP_ENABLED", "true")
    http_transport.build_mcp_http_app()

    assert len(await built[0].list_tools()) == 7
    assert await built[0].list_resources() == []

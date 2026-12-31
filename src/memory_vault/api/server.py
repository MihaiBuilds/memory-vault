"""Uvicorn entrypoint for the Memory Vault REST API."""

from __future__ import annotations

import sys

import uvicorn

from memory_vault.api.app import create_app
from memory_vault.config import settings

app = create_app()


def main() -> None:
    # On Windows uvicorn would make a Proactor event loop, which psycopg can't
    # use. With "none" it makes none, and the policy set in `memory_vault`
    # applies. Elsewhere uvicorn chooses, and takes uvloop when it is there.
    loop_choice = {"loop": "none"} if sys.platform == "win32" else {}
    uvicorn.run(
        "memory_vault.api.server:app",
        host=settings.api_host,
        port=settings.api_port,
        log_level="info",
        # The API does not use WebSockets: such a request is served as a normal
        # GET. uvicorn then logs two warnings, one of which says to install a
        # WebSocket library; that is expected, none is needed.
        ws="none",
        **loop_choice,
    )


if __name__ == "__main__":
    main()

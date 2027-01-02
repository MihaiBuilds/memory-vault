# Memory Vault

[![Tests](https://github.com/MihaiBuilds/memory-vault/actions/workflows/test.yml/badge.svg)](https://github.com/MihaiBuilds/memory-vault/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Latest Release](https://img.shields.io/github/v/release/MihaiBuilds/memory-vault)](https://github.com/MihaiBuilds/memory-vault/releases/latest)
[![Docker Image](https://ghcr-badge.egpl.dev/mihaibuilds/memory-vault/latest_tag?trim=major&label=docker)](https://github.com/MihaiBuilds/memory-vault/pkgs/container/memory-vault)
[![MCP Registry](https://img.shields.io/badge/MCP_Registry-listed-brightgreen)](https://registry.modelcontextprotocol.io/?q=mihaibuilds)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

**The memory database for AI applications.** Self-hosted Postgres + pgvector with hybrid search, MCP-native, and a knowledge graph baked in.

Every conversation with Claude or ChatGPT starts from zero. No memory of what you built last week, what decisions you made last month, what problems you've already solved. You either re-explain everything from scratch, or paste in a wall of context and hope it fits in the window.

Memory Vault is the persistent layer underneath. It stores what you want your AI to remember — decisions, conversations, notes, project context — in a single Postgres database with hybrid semantic + keyword search. Claude can recall and store memories during any session via MCP, you can chat with your own memories through a local LLM, or you can build your own AI tool on top of the REST API.

---

![Memory Vault chat with sources](docs/images/chat-with-sources.png)

> _Chat with your vault using a local LLM. Every answer shows the exact memories it was grounded in — click any source to verify._

---

## Status

**v1.0 — released 2026-05-07.** First stable release of Memory Vault. M1-M7 (hybrid search, Docker, MCP, REST API, dashboard, knowledge graph, local LLM chat) all shipped and stable.

See [CHANGELOG.md](CHANGELOG.md) for the full per-release history, or [GitHub Releases](https://github.com/MihaiBuilds/memory-vault/releases) for the platform-native view.

Semver from here forward — the public surface (REST API endpoints, MCP tool signatures, DB schema) is stable. Breaking changes only on a major version bump.

---

## Quick Start (Docker)

```bash
git clone https://github.com/MihaiBuilds/memory-vault.git
cd memory-vault
docker compose up -d
```

That's it. PostgreSQL + pgvector + Memory Vault, running and ready. Migrations run automatically on first start.

```bash
# Check it's working
docker compose exec app memory-vault status

# Search
docker compose exec app memory-vault search "your query here"
```

To add a file, use the dashboard's **Ingest** page, or upload it through the API. Create a token first (it is shown once, copy it), then send the file from the folder you are in:

```bash
docker compose exec app memory-vault token create quickstart
read -rs MV_TOKEN && export MV_TOKEN   # paste the token it printed, then press Enter
curl -X POST http://localhost:8000/api/ingest/file \
  -H "Authorization: Bearer $MV_TOKEN" \
  -F "file=@notes.md" \
  -F "space=default"
```

`memory-vault ingest <path>` inside the container only sees files inside the container, not the folders of your computer, so a path from your computer gives "File not found" there. Use it on the host (see the [No-Docker quick start](#no-docker-quick-start)) or mount a folder into the container.

Data persists in a Docker volume — `docker compose down` and `up` again, your memories are still there.

Open `http://localhost:8000` in your browser to use the dashboard (Chat, Search, Browse, Graph, Ingest, Stats).

> **Windows users:** clone into WSL2, not a Windows path, and read [docs/windows.md](docs/windows.md) if you hit a line-ending error.

---

## No-Docker quick start

If you prefer running without Docker:

### Prerequisites

- Python 3.11+
- PostgreSQL 16 with [pgvector](https://github.com/pgvector/pgvector) extension
- [uv](https://docs.astral.sh/uv/) (recommended) or `pip` + `venv`

### Setup with uv (recommended)

```bash
# Clone
git clone https://github.com/MihaiBuilds/memory-vault.git
cd memory-vault

# Create virtual environment and install dependencies
uv sync

# Install the spaCy language model
uv run python -m spacy download en_core_web_sm

# Configure
cp .env.example .env
# Edit .env with your PostgreSQL credentials

# Run migrations
uv run memory-vault migrate

# Verify
uv run memory-vault status
```

### Setup with pip + venv (fallback)

If you don't want to install `uv`, plain `pip` + `venv` works too:

```bash
# Clone
git clone https://github.com/MihaiBuilds/memory-vault.git
cd memory-vault

# Create virtual environment
python -m venv .venv
source .venv/bin/activate

# Install dependencies
pip install -e .

# Install the spaCy language model
python -m spacy download en_core_web_sm

# Configure
cp .env.example .env
# Edit .env with your PostgreSQL credentials

# Run migrations
memory-vault migrate

# Verify
memory-vault status
```

### Usage

If you set up with `uv`, prefix commands with `uv run` (e.g. `uv run memory-vault search ...`). If you used `pip + venv`, activate the venv first (`source .venv/bin/activate`) and run commands directly:

```bash
# Ingest a file
memory-vault ingest notes.md --space default

# Search memories
memory-vault search "hybrid search architecture" --limit 5

# Check status
memory-vault status
```

---

## Features

- **Hybrid search** — semantic similarity + keyword matching combined, so you find the right memory even when you don't remember the exact words
- **MCP integration** — four tools (`recall`, `remember`, `forget`, `memory_status`) that Claude can use natively during any session
- **Local LLM chat** — query your own memories through LM Studio without sending anything to the cloud, with sources shown for every answer
- **Knowledge graph** — entities and relationships extracted automatically, connections between things emerge over time
- **Memory spaces** — separate namespaces for different projects or domains
- **REST API** — integrate AI memory into any application
- **One-command setup** — `docker compose up` and it's running
- **Self-hosted** — your data stays on your machine, always

---

## Architecture

![Memory Vault architecture](docs/images/architecture.png)

> _Postgres + pgvector at the core. The same memory layer is reachable from MCP (Claude), the dashboard chat page, the REST API, and any app you build on top._

Three things are deliberate about this stack:

- **One database, not two.** Vector embeddings, full-text indexes, and relational data all live in Postgres. No separate vector DB to keep in sync.
- **Frontend-agnostic.** The dashboard is one consumer of the API, not the API itself. MCP, REST, CLI, and your own apps are equal first-class clients.
- **CPU-only by default.** No GPU required. Embeddings (onnxruntime) and entity extraction (spaCy) both run on a normal laptop.

---

## Tech Stack

- **PostgreSQL 16 + pgvector** — vector storage and hybrid search in one database
- **Python 3.11+** — async backend with psycopg 3
- **onnxruntime** — runs the sentence-transformers `all-MiniLM-L6-v2` embedding model (384-d, on CPU, no PyTorch)
- **spaCy** — `en_core_web_sm` for entity extraction (CPU-only, no LLM calls)
- **FastAPI** — REST API with bearer auth, rate limiting, and OpenAPI docs
- **React 19 + Vite + TanStack Query** — web dashboard, baked into the main Docker image
- **Cytoscape.js + cose-bilkent** — force-directed knowledge graph rendering on the dashboard
- **Docker** — one-command deployment with `docker compose up`
- **MCP** — Claude integration via FastMCP (stdio transport)

---

## MCP Integration (Claude Desktop & Claude Code)

Memory Vault exposes seven tools via the [Model Context Protocol](https://modelcontextprotocol.io/) so Claude can read and write memories during any conversation.

### Tools

| Tool | Description |
|------|-------------|
| `recall` | Search memories with hybrid search (vector + full-text + RRF) |
| `remember` | Store a new memory — auto-classified and embedded |
| `forget` | Soft-delete a memory by chunk ID |
| `purge_forgotten` | Count the forgotten memories a purge would delete, and give the command. **Deletes nothing** |
| `move_memory` | Move a memory to another space, rebuilding its graph entries |
| `list_memories` | List the memories in a space, newest or most important first, with paging and short previews (read-only) |
| `memory_status` | Database health, chunk counts, embedding model info |

**`purge_forgotten` deletes nothing.** An agent can be steered by text inside a
recalled memory, so no MCP tool deletes a memory for good. The tool counts the
forgotten memories that are at least `older_than_days` old (default 30) and
returns the command that would delete them. To delete them, run that command
yourself, or add a purge schedule (see [Scheduling](#scheduling)):

```bash
memory-vault purge-forgotten --older-than <days>
# with Docker:
docker compose exec app memory-vault purge-forgotten --older-than <days>
```

A purge is permanent, and there is no command to restore a forgotten memory
today: un-forgetting a memory means editing the database by hand; its text can still be read over REST, and over MCP with `list_memories` (up to 1,000 characters of each), with `include_forgotten=true`.

The tool's reply tells the agent not to run the command and to show it to you.
That is guidance, not a control: nothing stops an agent that has a shell. If
you give an agent a shell, consider blocking `memory-vault purge-forgotten` and
`docker compose exec app memory-vault purge-forgotten` in that agent's own
permission settings.

Every tool except `memory_status` refuses an argument it does not declare, and
lists the ones it accepts. For how `recall` and `list_memories` read a space
name, see [Choosing spaces](#choosing-spaces).

A call that did not do what was asked is a tool error (`isError: true`) with a
plain sentence: a refused value, an id or a target space that is not found, a
database that is not available, or a fault in the server, which gives a
reference to the line in the server's log. "Nothing found" and "already exists"
are normal answers, and so is `memory_status` saying `offline`. Over HTTP, a
request made while the database is down gets a 503 instead.

`remember` takes `human` or `assistant` as `speaker`, and stores `assistant` when
it is left out: pass `human` for the user's own words. `purge_forgotten` takes an
`older_than_days` from 0 to 3650.

### Resources

| Resource | Description |
|----------|-------------|
| `memory://spaces` | List all memory spaces with chunk counts |
| `memory://stats` | Current system statistics |

Over HTTP, only the tools are available. The two resources are served over stdio; `memory_status` gives the counts on both.

A resource read reports an error when the database is not available.

### Setup — Claude Code

Make sure you've completed the [No-Docker quick start](#no-docker-quick-start) above (uv sync or pip install, plus the spaCy model download) so the `memory_vault` package is installed.

**Project scope** — add to your project's `.mcp.json`:

```json
{
  "mcpServers": {
    "memory-vault": {
      "command": "/path/to/memory-vault/.venv/bin/python",
      "args": ["-m", "memory_vault.mcp"],
      "env": {
        "DB_HOST": "localhost",
        "DB_PORT": "5432",
        "DB_NAME": "memory_vault",
        "DB_USER": "memory_vault",
        "DB_PASSWORD": "memory_vault"
      }
    }
  }
}
```

**Global scope** — to make memory-vault available in every Claude Code session, add the same server block to `~/.claude/.mcp.json`, then add `memory-vault` to `enabledMcpjsonServers` in `~/.claude/settings.json`:

```json
{
  "enabledMcpjsonServers": ["memory-vault"]
}
```

Verify with `claude mcp list` — `memory-vault` should show `connected`.

### Setup — Claude Desktop

Add the same server block to Claude Desktop's config (`Settings → Developer → Edit Config`), then restart Claude Desktop.

### Docker Users

If you're running Memory Vault via Docker, use `DB_HOST: "127.0.0.1"`. The bundled `docker-compose.yml` publishes the database on port 5432 of **this machine only** (`127.0.0.1:5432`), so a client on the same machine can reach it, and other machines cannot (on Docker Engine older than 28.3.3 this is not fully private; see the [threat model](docs/threat-model.md#network-scoping)):

```json
{
  "mcpServers": {
    "memory-vault": {
      "command": "/path/to/memory-vault/.venv/bin/python",
      "args": ["-m", "memory_vault.mcp"],
      "env": {
        "DB_HOST": "127.0.0.1",
        "DB_PORT": "5432",
        "DB_NAME": "memory_vault",
        "DB_USER": "memory_vault",
        "DB_PASSWORD": "memory_vault"
      }
    }
  }
}
```

> The MCP server runs on the host (not inside Docker) and connects to the PostgreSQL container over the published port.

**Reaching the database from another machine.** The default password is published in this repository, so the compose file does not put the database on your network. If you need it on purpose, change the `ports:` line of the `db` service to the address you want, and change `POSTGRES_PASSWORD` and `DB_PASSWORD` to your own password first. Before 1.8.0 the port was published on every interface; if you upgrade and relied on that, add it back the same way.

**The `memory-vault-mcp` image.** Run the image on the compose project's network and point it at the database service by name. Replace `memory-vault` in `memory-vault_default` with your compose project name (by default, the folder's name; `docker compose ls` shows it):

```bash
docker run --rm -i --network memory-vault_default -e DB_HOST=db -e DB_PORT=5432 -e DB_NAME=memory_vault -e DB_USER=memory_vault -e DB_PASSWORD=memory_vault ghcr.io/mihaibuilds/memory-vault-mcp:1.9.0
```

As an MCP client setting, the same command is `"command": "docker"` with those words after `docker` as `"args"`. This form does not use the published port, so it does not depend on how your Docker handles `host.docker.internal`. The registry listing mentions that name for a database on the host. It reaches the loopback port above on Docker Desktop (checked on macOS); on Linux it does not reach the database, with or without `--add-host=host.docker.internal:host-gateway`: without it the name does not resolve, and with it the name points at an address the published port does not listen on, so the connection is refused. Use the compose-network form there.

### Verify It Works

Once configured, Claude will have access to the memory tools. Try:

> "Use memory_status to check the memory system."

> "Remember that we chose Redis for the session cache."

> "Recall everything about hybrid search."

### Troubleshooting

- **`ModuleNotFoundError` on startup** — the virtual environment isn't installed; re-run `uv sync` (or `pip install -e .`) in the repo directory.
- **`spaCy model 'en_core_web_sm' not installed` in the logs** — memories are still saved, but without graph entities. Re-run `python -m spacy download en_core_web_sm`.
- **Server shows `failed` in Claude Code** — run `claude --debug mcp` to see the server's error output.
- **Tools not available in Claude Code despite server connecting** — confirm `memory-vault` is listed in `enabledMcpjsonServers` in `~/.claude/settings.json`.
- **Connection refused with Docker running** — use `DB_HOST: "127.0.0.1"` instead of `"localhost"`.

### Remote access over HTTP

Everything above runs MCP over stdio, which assumes the client and the server
are on the same machine. If your client is somewhere else — Claude Desktop on
another machine, an agent harness in a different container — Memory Vault can
also serve MCP over HTTP. It speaks both HTTP transports in the MCP spec,
because clients split between them: SSE, and the newer Streamable HTTP.

**It is off by default.** A memory store is not something to start listening on
a port without being asked:

```bash
MCP_HTTP_ENABLED=true
```

Both transports then mount at `/api/mcp` on the same port as the REST API:

| Transport | URL |
|---|---|
| Streamable HTTP | `http://<host>:8000/api/mcp/http` |
| SSE | `http://<host>:8000/api/mcp/sse` |

Use whichever your client supports. A client that speaks only one of them
cannot fall back to the other, which is why both are there.

**Every request needs a token**, created the same way as for the REST API:

```bash
memory-vault token create my-remote-client
```

Clients differ in how they express a remote MCP server, but they all need the
same three things — the transport, the URL, and the token. In the shape most
of them use, for Streamable HTTP:

```json
{
  "mcpServers": {
    "memory-vault": {
      "type": "http",
      "url": "http://192.168.1.50:8000/api/mcp/http",
      "headers": { "Authorization": "Bearer mv_your-token-here" }
    }
  }
}
```

and for SSE:

```json
{
  "mcpServers": {
    "memory-vault": {
      "type": "sse",
      "url": "http://192.168.1.50:8000/api/mcp/sse",
      "headers": { "Authorization": "Bearer mv_your-token-here" }
    }
  }
}
```

Clients name the transport type differently — `http` and `streamable-http`
are both common for the first — so check what yours expects. What matters is
that the type and the URL agree: a Streamable HTTP client pointed at the SSE
URL gets `405`, covered below.

#### Say which hostnames are yours

Memory Vault answers only to hostnames you have declared, and refuses anything
else with **HTTP 421**. That check is what stops a page in a browser resolving
its own domain to `127.0.0.1` and reaching your memory store through your
machine.

The default covers a client on the same machine (`localhost` and `127.0.0.1`,
on any port). Reaching it by any other name — a LAN address, a container name,
a hostname behind a reverse proxy — means saying so:

```bash
MCP_HTTP_ALLOWED_HOSTS=memory.internal:8000,192.168.1.50:8000
```

The list **replaces** the default rather than adding to it, so include
`localhost:*` if you still want local clients. A `host:*` entry matches that
host on any port.

If a client gets `421 Misdirected Request`, this is why: the name it used is
not on the list.

#### If a client gets `405 Method Not Allowed`

The SSE endpoint accepts only `GET`, so a `405` means a client sent a `POST` to
`/api/mcp/sse`. Two different causes produce it, and they have different fixes.

**The client speaks Streamable HTTP.** A Streamable HTTP client skips the SSE
handshake described below: it `POST`s every message straight to the URL it was
given. Pointed at `/api/mcp/sse`, every request it makes gets `405`. Point it
at `/api/mcp/http` instead.

**The client speaks SSE but posts to the wrong URL.** SSE is a two-part
transport. `GET /api/mcp/sse` opens the stream, and the first thing the stream
sends is an `endpoint` event naming a *second* URL to post to:

```
event: endpoint
data: /api/mcp/messages/?session_id=80311fc8872243a6a2e15c397be63e8f
```

Every JSON-RPC message goes to that URL, not back to `/sse`. A client that
posts to `/sse` instead has a bug resolving that URL, and there is nothing to
change on the server. To confirm the server is behaving, open the stream and
post to the URL it hands back:

```bash
TOKEN=mv_your-token-here
curl -sN -H "Authorization: Bearer $TOKEN" http://<host>:8000/api/mcp/sse
# note the session_id from the endpoint event, then in another shell:
curl -s -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}' \
  "http://<host>:8000/api/mcp/messages/?session_id=<id>"
```

A healthy server answers `202 Accepted` and the `initialize` result arrives on
the open stream. Two adjacent errors on that URL: `400 session_id is required`
if the query parameter is missing, and `404 Could not find session` if the
stream it belonged to has closed.

#### Security

**`API_AUTH_ENABLED=false` does not open the MCP transport.** That setting is a
local-development convenience for the REST API, and it deliberately stops
there — an unauthenticated REST API on your own laptop is a convenience, while
an unauthenticated memory store on a listening port is how instances end up
public. With the flag off, `/api/spaces` answers without a token while
`/api/mcp/http` and `/api/mcp/sse` still answer `401`.

Two things worth knowing before you expose the port:

- **Bind to somewhere sensible.** Publishing the container port on `0.0.0.0`
  reaches the whole network. Bind to a LAN address or keep it behind a reverse
  proxy or tunnel.
- **There is no transport encryption.** Tokens travel in a header, so put TLS
  in front of it — a reverse proxy or a tunnel — for anything crossing a
  network you do not control.

Tokens behave exactly as they do for the REST API: revoke one with
`memory-vault token revoke <prefix>` and it stops working on both surfaces at
once, because both check the same table.

**stdio keeps working unchanged.** This is an additional way in, not a
replacement, and enabling it changes nothing for existing clients.

---

## Local LLM Chat

Memory Vault includes a chat page that lets you talk to your own memories using a local LLM — no cloud, no OpenAI key, no telemetry. The dashboard runs hybrid search against your vault, builds a context block from the top hits, and streams the answer back from a model running on your machine.

**Sources are shown with every answer.** Every response includes the exact chunks the LLM used, with similarity scores. Click **show** under an answer to list them; hover a source for a short preview of its text, and click it to read the full memory in the side panel. Check that the answer is grounded in your data, not invented. This is the differentiator vs. opaque chat-over-docs tools — you always know what the model saw.

### Setup

Memory Vault uses **LM Studio** as the local LLM provider in v1.0.

1. Download and install [LM Studio](https://lmstudio.ai/).
2. Load a **non-thinking** model — Qwen2.5 (7B+), Llama 3 (8B+), or similar. Avoid Qwen3, DeepSeek-R1, and o1-style reasoning models — they emit chain-of-thought into the answer and break the RAG flow.
3. Start the local server (LM Studio → Developer tab → Start Server). Default address: `http://localhost:1234`.
4. Open the Memory Vault dashboard → **Chat** page → **Settings** → confirm the Local LLM URL points at your LM Studio instance. The model is auto-detected. **New chat** clears the conversation.

**With Docker:** inside the container, `localhost` is the container itself, so the default `http://localhost:1234` gives "Cannot connect to local LLM". In **Settings**, enter `http://host.docker.internal:1234` instead. LM Studio's "Serve on Local Network" can stay off. This was tested with Docker Desktop on macOS only; on other systems the address or the LM Studio setting may differ.

That's it. Ask a question; the dashboard retrieves relevant chunks, sends them with your question to LM Studio, and streams the answer back.

**When there is no answer:** the chat says so if the model returns no text, sends only its reasoning, or reports an error (its first 300 characters are shown). The question goes back into the field, ready to send again, and a question without an answer is not sent to the model as part of the next one. **Stop** ends an answer and keeps the text that has arrived. A question can be up to 8,000 characters long.

### How it works

1. Hybrid search retrieves the top chunks for your question (same engine as `/api/search` and MCP `recall`)
2. Top hits and your earlier turns are packed into a 6,000-token context budget. The earlier turns of the chat go to the model with each question, so a follow-up such as "explain that again" has its context; when the budget is full, the oldest turns are dropped first, then the lowest-similarity chunks
3. LM Studio generates an answer streamed token-by-token via Server-Sent Events
4. Sources arrive **first** in the stream, so the UI shows "based on N memories" before tokens start flowing

### Why LM Studio first

LM Studio's native API supports `reasoning="off"`, which is the only reliable way to suppress chain-of-thought from thinking models in a RAG flow. Memory Vault uses the native API by default and falls back to OpenAI-compat (`/v1/chat/completions`) with `<think>...</think>` stripping if the native API isn't available.

---

## REST API

Every MCP tool is also exposed as an HTTP endpoint so you can integrate Memory Vault into any app, script, or language. The API is served by FastAPI at `http://localhost:8000` when you run `docker compose up`.

- **Interactive docs:** http://localhost:8000/docs
- **OpenAPI schema:** http://localhost:8000/openapi.json

The auto-generated `/docs` page is the canonical API reference — it stays in sync with the code. The summary below is for orientation.

### Authentication

All endpoints except `/api/health` require a bearer token. Create one via the CLI:

```bash
docker compose exec app memory-vault token create my-app
```

The plaintext token is shown **once** — copy it immediately. Then send it as a header:

```bash
curl -H "Authorization: Bearer mv_..." http://localhost:8000/api/spaces
```

Manage tokens:

```bash
memory-vault token list
memory-vault token revoke mv_abc1234
```

To disable auth entirely, set `API_AUTH_ENABLED=false`. Use this only on a
machine that no one else can reach: with login off, anything that can reach the
port can read and change your memories. In `docker-compose.yml`, publish the port
as `"127.0.0.1:8000:8000"` so only this machine can connect. With login off the
server answers only to `localhost`, `127.0.0.1` and `[::1]`, and only to pages
from its own address; to use another name or page, list it in
`API_CORS_ORIGINS` (a `*` there counts as no origin). MCP over HTTP always needs
a token.

### Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `GET`    | `/api/health`           | Service + database health (no auth) |
| `GET`    | `/api/spaces`           | List memory spaces with chunk counts |
| `POST`   | `/api/search`           | Hybrid search (vector + full-text + RRF) |
| `GET`    | `/api/search/quality`   | How well recent searches have been matching |
| `GET`    | `/api/chunks`           | List chunks with pagination and filters |
| `GET`    | `/api/chunks/{id}`      | Get a single chunk |
| `DELETE` | `/api/chunks/{id}`      | Soft-delete (forget) a chunk |
| `POST`   | `/api/ingest/text`      | Ingest a text string as a chunk |
| `POST`   | `/api/ingest/file`      | Upload a file through the ingestion pipeline |
| `POST`   | `/api/chat`             | RAG chat over hybrid search (non-streaming) |
| `POST`   | `/api/chat/stream`      | RAG chat with token-by-token SSE streaming |

### Choosing spaces

One rule covers `spaces` in `/api/search`, `/api/chat`, `/api/chat/stream` and
`recall`, and `space` in `/api/chunks`, the graph's `entities`, `relationships`
and `visualize`, `list_memories` and `memory-vault search --space`:

| You send | What happens |
|----------|--------------|
| Nothing, or `null` | Every space is read |
| `[]`, `""`, only white space, or a list with such a name | Refused: leave it out to use every space |
| A name with a NUL character or half a character | Refused |
| A name that no space has | No error. The known spaces are read; with none known there are no results |

A refused request gets a 422 from the REST API, a tool error (`isError: true`)
from the MCP tools, and one line with exit code 1 from the command line. A 422
gives `loc`, `msg` and `type`; its `input` is always `null`.

An unknown name is named in the answer. REST answers list it in
`unknown_spaces` (in `/api/chat/stream`, in the `sources` event). The MCP tools
add `unknown_spaces` and `available_spaces`, with at most 20 names in each and a
count of the rest. The command line prints `Unknown space: <name>` on stderr.

When storing, `/api/ingest/text` and the uploads go to `default` if `space` is
left out, refuse an empty one, and create a new space on the first write. The
MCP tools and the command line refuse a space that does not exist.

`/api/search`, both chat routes, `/api/ingest/text` and both uploads refuse a
field they do not know and name it. The uploads also refuse `space` sent twice
or as a file, and the single upload a second `file`. The chat routes refuse a
model key with white space, control or non-ASCII characters. The MCP tools never
read the text `"null"` as every space.

An upload is complete only when the closing boundary of its multipart body has
arrived. If it ends before that, both upload routes answer 400 and nothing of it
is stored: send it again. `curl` and other HTTP libraries write the boundary
themselves. A boundary longer than 256 bytes is refused too.

### Example — search

```bash
curl -X POST http://localhost:8000/api/search \
  -H "Authorization: Bearer $MV_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "query": "how does hybrid search work",
    "spaces": ["default"],
    "limit": 5
  }'
```

### Example — search quality

```bash
curl http://localhost:8000/api/search/quality \
  -H "Authorization: Bearer $MV_TOKEN"
```

```json
{
  "queries": 42,
  "window_hours": 24,
  "avg_top_similarity": 0.51,
  "weak_matches": 6,
  "empty_results": 0,
  "weak_threshold": 0.35
}
```

Aggregated from searches that already ran — asking costs nothing and runs no
query of its own. It reports each search's *best* hit rather than the mean of
its top-K, because a search returns as many rows as you asked for whatever the
vault holds; averaging down the ranks measures your `limit` as much as the
quality of the match.

`weak_matches` is the number worth watching. A search that finds nothing
relevant still returns its closest guesses, so `empty_results` stays near zero
even when nothing is being answered well. A high weak count usually means the
answers were never stored, rather than that search is failing to find them.

The Stats page in the web UI shows the same figures.

### Example — ingest text

```bash
curl -X POST http://localhost:8000/api/ingest/text \
  -H "Authorization: Bearer $MV_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text": "Decided to use RRF for hybrid merging", "space": "default"}'
```

### Example — upload a file

```bash
curl -X POST http://localhost:8000/api/ingest/file \
  -H "Authorization: Bearer $MV_TOKEN" \
  -F "file=@notes.md" \
  -F "space=default"
```

### Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `API_HOST` | `0.0.0.0` | Bind address |
| `API_PORT` | `8000` | Port the app listens on. With Docker this is the port inside the container: for another port on your machine, change only the left side of `ports`, such as `"9000:8000"` |
| `API_AUTH_ENABLED` | `true` | Set `false` to disable bearer auth, only on a machine no one else can reach |
| `API_CORS_ORIGINS` | `*` | Comma-separated allowed origins, or `*`. With login off, `*` counts as no origin |
| `API_RATE_LIMIT_PER_MIN` | `120` | Request limit per minute: per valid token, and per address for everything else. Must be 1 or more |

---

## Dashboard

Memory Vault ships with a web UI baked into the same Docker image as the API — no separate deploy, no extra port. Open `http://localhost:8000` in your browser after `docker compose up`.

Six pages:

- **Chat** — talk to your vault with a local LLM, sources shown for every answer (default landing page)
- **Search** — hybrid search with space filter, similarity scores, and the full text of every hit; after you change the space or the number of results, press **Search** again. A search can be up to 8,000 characters long
- **Browse** — paginated chunk list with space + sort filters, two-step inline forget (see below)
- **Graph** — force-directed knowledge graph (Cytoscape.js), pan/zoom, click a node to see its mentions and related entities, filters for space / type / min-mentions / max-nodes, and a **Read these memories** link for the memories behind an entity
- **Ingest** — paste text or upload `.md`, `.txt` and `.json` files (one at a time in v1.0), by drag and drop or with **Choose files**; per-file status with the reason for a failed file, a retry for failed ones, batch summary; you can create a new space from the space dropdown
- **Stats** — system health, total chunks, spaces table with visual distribution, the search quality card, a warning for a very large space, and deleting a space; the health rows refresh every 10 seconds, the rest every 30

### Forgetting a memory

On the Browse page, **Forget** asks once more ("Forget? It is hidden, not erased."). A forgotten memory is hidden from search, chat and the lists, but its text stays in the database (and in any backup made earlier, even after a purge), and it can still be read over the REST API, and over MCP with `list_memories` (up to 1,000 characters of each), with `include_forgotten=true`. To remove forgotten memories for good, run the purge command:

```bash
docker compose exec app memory-vault purge-forgotten
```

By default it removes only memories forgotten 30 or more days ago; `--older-than <days>` changes that. A purge is permanent. The command line is described under [MCP Integration](#mcp-integration-claude-desktop--claude-code).

### Access

The dashboard uses the same bearer token as the API. Create one and paste it into the dashboard's token screen:

```bash
docker compose exec app memory-vault token create dashboard
```

The plaintext token is shown **once** — copy it immediately. Open `http://localhost:8000`, paste into the prompt, and the dashboard stores it in `localStorage` under `memory-vault-token`. You won't be asked again on that browser.

### Rotating or revoking

```bash
# See which tokens exist
docker compose exec app memory-vault token list

# Revoke by prefix (shown in list output)
docker compose exec app memory-vault token revoke mv_abc1234

# Create a new one
docker compose exec app memory-vault token create dashboard
```

After revoking, the dashboard will hit a 401 on its next request, clear the stored token and say that it was not accepted, so that you can paste the new one.

With `API_AUTH_ENABLED=false` the dashboard opens without asking for a token.

### Troubleshooting

- **Prompted for token every reload:** your browser is blocking `localStorage` (private mode, strict cookie settings). Use a normal window or allow storage for `localhost`.
- **401 on every request:** the token was revoked or `API_AUTH_ENABLED` changed. Create a fresh token and paste it in.
- **Dashboard shows but API calls fail with CORS:** you're hitting the API on a different origin than the dashboard. The baked-in build avoids this — use `http://localhost:8000`, not the dev server, unless you know what you're doing.
- **Running the dev server:** `cd web && npm install && npm run dev` serves the UI at `http://localhost:5173` with API calls proxied to `:8000`. For development only.
- **Windows-specific issues:** see [docs/windows.md](docs/windows.md).
- **Reporting a bug:** run `docker compose exec app memory-vault diagnose` (or `memory-vault diagnose` on the host for a fuller bundle including `docker compose ps` + db logs). The command writes a `memory-vault-diagnostic-YYYY-MM-DD-HHMMSS.zip` containing app logs, status, OS info, and redacted env vars, and prints where it is. With the shipped `docker-compose.yml` the app's working folder is read-only, so the zip goes next to the log file; copy it out with `docker compose cp app:/var/log/memory-vault/<file> .`, where `<file>` is the name the command printed. Bearer tokens, passwords, authorization headers, `mv_` tokens, some common kinds of key and addresses are auto-scrubbed, the computer's name is not added, and the home folder is written as `~` — but please review the bundle before attaching it to a public GitHub issue. Make the bundle at the default level. A log written with DEBUG, or before this version, can hold parts of your memories and keys: don't attach it.
- **Quoting a request ID:** every API response carries an `X-Request-ID` header (UUID hex). Include it in bug reports — it finds the line that a fault in that request left in the structured JSON logs. At the default `LOG_LEVEL`, that line has the kind of error and its place. For the traceback, set `LOG_LEVEL=DEBUG` (with Docker Compose, change it in `docker-compose.yml`) and cause the fault again.

---

## How It Works

### Hybrid Search

Memory Vault combines two search methods and merges the results:

1. **Vector search** — converts your query to an embedding, finds semantically similar chunks via HNSW index
2. **Full-text search** — keyword matching via PostgreSQL tsvector + GIN index
3. **RRF merging** — Reciprocal Rank Fusion combines both ranked lists so neither method dominates

This means you find the right memory whether you remember the exact words or just the concept.

### Query Enrichment

Before searching, Memory Vault generates up to 3 query variations using the embedding model's WordPiece tokenizer to extract key technical terms. This improves recall without losing precision.

### Ingestion Pipeline

Async queue-based pipeline with adapters for different input formats:

- **Markdown** — splits by headings, preserves structure
- **Plain text** — paragraph-based with smart merging
- **Claude JSON** — parses Claude conversation exports

### Knowledge Graph

Memory Vault extracts entities and relationships from every ingested chunk and stores them alongside your memories. Click the **Graph** page in the dashboard to see how the things you've stored connect to each other.

**How extraction works:**

- **spaCy NER** — the small `en_core_web_sm` model (~15 MB, CPU-only) tags `PERSON`, `ORG`, and `PRODUCT` entities, mapped to **Person**, **Project**, and **Tool** respectively.
- **Concept extraction** — multi-token noun phrases that appear at least twice within a chunk become **Concept** entities. No LLM, no API calls.
- **Co-occurrence relationships** — two entities found in the same part of a chunk produce a `related_to` relationship. A chunk of up to 10,000 characters is one part; a longer one is read in parts of at most 10,000, for up to 60 seconds, and gets at most 100,000 relationships. Edge weight grows with co-occurrence count across chunks.
- **Per-space deduplication** — entities are deduplicated by `(lower(name), type, space)`, so the same entity stays one node within a space without merging across unrelated projects.

The whole pipeline runs synchronously on ingest, on the same CPU that runs the embeddings — no extra services, no external API costs.

These trade-offs are deliberate. spaCy + co-occurrence is fast, free, and gets you 80% of the way to a useful graph at 0% of the LLM cost. The honest gaps are documented in the [Limitations](#limitations) section below.

---

## Scheduling

Memory Vault runs nothing on a timer by default. The scheduler is **off unless
you start `memory-vault scheduler`**, and it does nothing until you add a
schedule. The API and `scripts/start.sh` never start it.

```bash
# Add a schedule (the command line is the only way to create one)
memory-vault schedule add nightly-purge --cron "0 3 * * *" --op purge-forgotten --older-than 30
memory-vault schedule add warm --cron "*/30 * * * *" --op warm-index
memory-vault schedule list
memory-vault schedule remove warm

# Run the scheduler (until SIGTERM or Ctrl-C)
memory-vault scheduler
```

With Docker, the scheduler is a service under the `scheduler` profile, so a
plain `docker compose up` does not start it:

```bash
docker compose --profile scheduler up -d
docker compose exec app memory-vault schedule add nightly-purge --cron "0 3 * * *" --op purge-forgotten
```

What to know:

- **Operations.** Two, from a fixed list: `purge-forgotten` and `warm-index`.
  A schedule cannot run anything else.
- **UTC only.** Cron expressions are read as UTC. Translate your local time yourself.
- **Cron syntax.** Standard 5 fields: minute, hour, day of month, month, day of
  week. Six or seven fields, `@daily`-style nicknames, and the extensions `L`,
  `#`, `H` and `R` (random) are rejected, as is an expression that can never match
  (`0 0 30 2 *`). When both the day of month and the day of week are set, a day
  matching either one fires, as in standard cron: `0 0 13 * 5` runs on the
  13th and on every Friday.
- **Scheduled purges keep at least 7 days** of forgotten memories. `--older-than`
  takes 7 to 3650 days (default 30), and there is no way to go lower. A manual
  `memory-vault purge-forgotten` is unchanged. The MCP tool `purge_forgotten`
  only counts and deletes nothing.
- **Missed runs are skipped, not caught up.** If the scheduler was stopped
  while a schedule came due, it fires once when the scheduler starts again,
  then carries on from the next slot.
- **One scheduler at a time.** A second scheduler against the same database
  exits with an error. A scheduler that loses its database connection exits
  too, and the Docker service restarts it.
- **One statement is cut off after 10 minutes.** The scheduler's connections to
  Postgres give up on any single statement after 10 minutes (a fixed limit, not
  a setting), and the run is recorded as failed. The API, MCP and the other
  commands keep the server's default.
- **A purge that hits that limit rolls back completely** and fails again on each
  run until someone purges by hand with `memory-vault purge-forgotten`, which
  has no limit. It shows in `memory-vault schedule list` and in the log.
- **PgBouncer rejects the `options` start-up parameter** the limit is sent in
  (unless it is set to ignore it), so the scheduler must connect to Postgres
  directly, not through a pooler. If PgBouncer ignores the parameter, the
  scheduler has no statement timeout at all.
- **Run `memory-vault migrate` first.** If `schedule add`, `list` or `remove` says
  the schedules table does not exist, migration 010 has not run yet. The Docker
  image runs it on start.
- **Logs.** Error text stored on the schedule row and written to the log has secrets hidden, and
  schedule names are written escaped. At the default `LOG_LEVEL=INFO` no
  traceback is written. `LOG_LEVEL=DEBUG` makes the scheduler write full
  tracebacks, with unredacted error text, to its log file: use it to debug, then
  turn it off.
- **A broken schedule is disabled.** A row that was edited into something
  invalid is not retried every few seconds: it is disabled and marked failed.
  `memory-vault schedule list` shows each schedule's next run, last status and
  last result (for a purge, how many were removed and how many remain).

---

## Performance Tuning

Memory Vault ships with `maintenance_work_mem = 1 GB` as the default in the bundled `docker-compose.yml`. The stock PostgreSQL default is 64 MB, which makes HNSW index builds on pgvector painfully slow once your corpus grows past a few thousand chunks.

If you're running on a host with **16 GB of RAM or more**, bumping this to 2 GB gives faster index rebuilds, as long as you raise the container's shared memory with it. Postgres builds a big vector index in parallel, in shared memory of the size of `maintenance_work_mem`, and Docker gives a container only 64 MB unless told otherwise. If the shared memory is smaller, a restore or `REINDEX` of a few thousand memories or more drops the vector index and only writes `could not resize shared memory segment` to the database log. The bundled file sets `shm_size: 1536m` for the 1 GB setting; for 2 GB, edit the `command:` block and `shm_size` together in `docker-compose.yml`, keeping `shm_size` above `maintenance_work_mem`:

```yaml
db:
  image: pgvector/pgvector:pg16
  shm_size: 3gb
  command:
    - postgres
    - -c
    - maintenance_work_mem=2GB
```

If you're running on a small box (4 GB total RAM or less, e.g. a tiny VPS), you may want to drop this back down to 256 MB so the rest of the system has breathing room. Memory Vault still works at the stock 64 MB default — it's just slower on large index rebuilds. If you lower the setting, `shm_size` can stay as it is.

---

## Backup and restore

Back up the database with `pg_dump` in its custom format, from the `db` service:

```bash
(umask 077; docker compose exec -T db pg_dump -U memory_vault -Fc memory_vault > memory_vault.dump)
```

`-T` keeps Docker from changing the binary output, and `umask 077` in the brackets makes the file readable by you only. The file holds everything, including memory text, token hashes and the search history, so keep it as private as the database.

To restore on a new machine, or into a fresh volume, start only the database and wait until it is ready (`--wait`; without it the command returns early and the restore cannot connect). The image creates an empty `memory_vault` database; restore into it:

```bash
docker compose up -d --wait db
docker compose exec -T db pg_restore -U memory_vault -d memory_vault < memory_vault.dump
```

`pg_restore` ends with `errors ignored on restore` and exit code 1. The errors to expect are lines like `role "memory_vault_app" does not exist` on `GRANT` and `ALTER DEFAULT PRIVILEGES` statements: they are the grants for the optional [least-privilege roles](docs/threat-model.md#least-privilege-database-roles), which a new database does not have, and your data is not affected. If you use those roles, create them before you restore and the errors do not appear. Any other error is worth reading.

**Check the result** before you rely on it. The row count must match the one before the dump, and the vector index must be back (the second number must be 1):

```bash
docker compose exec -T db psql -U memory_vault -d memory_vault -c "SELECT count(*) FROM chunks" -c "SELECT count(*) FROM pg_indexes WHERE indexname = 'chunks_embedding_idx'"
```

If the index is missing, the database log has `could not resize shared memory segment`: the `db` service has too little shared memory (see [Performance Tuning](#performance-tuning)). Fix `shm_size`, then build the index again:

```bash
docker compose exec -T db psql -U memory_vault -d memory_vault -c "CREATE INDEX chunks_embedding_idx ON chunks USING hnsw (embedding vector_cosine_ops)"
```

Start the app only when the result is right, because the app fills an empty database with its own tables, and a restore into that fails. Then start everything:

```bash
docker compose up -d
```

**Never restore into a database the app has already started on.** Its tables exist already, so the restore fails on them with `already exists` errors and ends with the same `errors ignored` line and exit code 1 as a harmless restore, and the data you meant to bring back can be missing. Restore into an empty database only. To try a restore without touching your data, make a second database and restore into that:

```bash
docker compose exec -T db createdb -U memory_vault restore_test
docker compose exec -T db pg_restore -U memory_vault -d restore_test < memory_vault.dump
```

---

## Starting at boot

In the bundled `docker-compose.yml`, `db` and `app` (and `scheduler`) have `restart: unless-stopped`. Memory Vault starts again after a reboot, a Docker restart or a crash, until you run `docker compose stop` or `docker compose down`. After a reboot the dashboard's port 8000 is open on your network again, as the compose file publishes it on every interface; see [Authentication](#authentication) for how to limit it to this machine. After a reboot Docker starts the containers without waiting for each other, so `app` can start before the database is ready; it then waits up to 30 seconds, exits, and Docker starts it again until the database answers.

To turn it off, delete the `restart: unless-stopped` lines (all of them) and run `docker compose up -d` again. For containers that are already running, this takes effect at once:

```bash
docker update --restart=no $(docker compose ps -q)
```

## Renaming a space whose name ends in a line break

Older versions accepted a space name that ends in a line break, which looks the same as the name without it. To see whether you have one, and to rename it (here `work` followed by a line break becomes `work`), run:

```bash
docker compose exec db psql -U memory_vault -d memory_vault -c "SELECT id, name, length(name) FROM memory_spaces ORDER BY id"
docker compose exec db psql -U memory_vault -d memory_vault -c "UPDATE memory_spaces SET name = 'work' WHERE name = E'work\n'"
```

The memories and graph entries of a space follow the rename, because they are stored by the space's number. If a space called `work` exists already, the rename is refused: pick another name, or move the memories to the other space first.

---

## Limitations

### v1.0 limitations (honest)

- **English-only NER.** `en_core_web_sm` is English-trained; non-English text gets little to no useful entity extraction. Hybrid search and chat are set up for English too: keyword search uses PostgreSQL's `english` text search configuration, and the embedding model (`all-MiniLM-L6-v2`) lists English as its language. You can store and search text in other languages, but search quality for it has not been measured.
- **NER is context-dependent.** spaCy decides PERSON vs. ORG based on the surrounding sentence. The same name can land as both Person and Project entities depending on syntactic role.
- **No fuzzy entity matching.** "PostgreSQL" and "Postgres" are separate entities. No alias merging in v1.0.
- **No re-extraction on edit.** If you forget a chunk and re-ingest a corrected version, the new entities are added; the old ones aren't cleaned up automatically.
- **Single-instance.** No multi-user / multi-tenant. One vault per deployment. Team features are PRO.
- **LM Studio only for chat.** No Ollama provider in v1.0.
- **The meaning search reads the first 240 words or so.** The embedding model reads about 256 tokens, roughly the first 240 words, of each memory. Words after that do not change how the memory ranks in the meaning search; the keyword search still sees all of the text. A long note works better stored as several shorter memories.
- **Re-importing a changed file keeps the old parts.** Importing the same file twice adds nothing, but importing a changed file adds its new parts next to the old ones, and a new section at the top of a file makes the parts below it appear twice. Forget the old parts first if you want only the new version.

---

## PRO tier (planned)

Team features, advanced analytics, hosted tier. The free / open-source core stays free forever — open-core, not bait-and-switch.

---

## FAQ

### How is this different from claude-mem / cognee / Mem0?

Different layer of the stack. Filesystem-based tools (claude-mem, claudesidian, obsidian-second-brain) keep markdown notes on disk and use grep/read at retrieval time. They work great until your vault grows past a few thousand notes — then grep gets slow and semantic recall isn't there. Memory Vault is a database-backed memory layer (Postgres + pgvector + tsvector + RRF) designed to scale and to be built on top of. Frontend-agnostic. Use it through MCP, REST, the dashboard, or your own app — all equal first-class clients.

cognee and Mem0 are closer in stack but cloud-first or SDK-first. Memory Vault is self-hosted infrastructure-first.

### Do I need a GPU?

No. Default embeddings (`all-MiniLM-L6-v2`, 384-d) and entity extraction (`en_core_web_sm`) both run on CPU. Local LLM chat uses LM Studio on whatever hardware you have — a modern 16 GB-RAM machine handles 7B-parameter models comfortably.

### Is my data sent to the cloud?

No. Memory Vault is self-hosted end-to-end. Embeddings are local (onnxruntime), entity extraction is local (spaCy), chat uses your local LM Studio instance. No telemetry, no API calls to OpenAI / Anthropic / anyone. Your data stays on your machine, period.

### Can I use it without Claude?

Yes. The MCP integration is one of three interfaces. The REST API and dashboard work standalone. Use the chat page with any local LLM (LM Studio supports many open-weights models), or build your own AI tool on top of the API.

### What languages does NER support?

English only in v1.0. The default spaCy model is English-trained — non-English text gets little to no useful entity extraction. No multilingual NER in v1.0. Hybrid search and chat are set up for English too: keyword search uses PostgreSQL's `english` text search configuration, and the embedding model (`all-MiniLM-L6-v2`) lists English as its language. You can store and search text in other languages, but search quality for it has not been measured.

### How much disk and RAM does it need?

Roughly: 2 GB disk (Docker image + Postgres data + spaCy + embedding model), 1-2 GB RAM idle, 4 GB+ recommended for active use. The bundled config sets `maintenance_work_mem=1GB` for fast HNSW index builds — drop it to 256 MB on a small VPS.

### Can I run multiple Memory Vault instances?

Yes. Each instance is a single `docker compose up`. Use separate compose project names (`docker compose -p mv-personal up`, `docker compose -p mv-work up`) to keep them isolated, or clone into separate directories.

### What happens to my data on future updates?

Migrations are versioned and forward-only. To update, change both `memory-vault` image tags in your `docker-compose.yml` to the new version and keep your other settings. If you cloned the repository and never changed that file, `git pull` does it for you. Then `docker compose pull && docker compose up -d` runs new migrations on start. If you use the scheduler, run `docker compose --profile scheduler pull && docker compose --profile scheduler up -d` instead. If your MCP client runs the `memory-vault-mcp` image, change its tag to the new version too. Schema changes will be additive within v1.x — no destructive migrations on a minor version bump. That's part of the v1.x semver promise.

---

## Contributing

Memory Vault is MIT-licensed and PRs are welcome. See:

- [CONTRIBUTING.md](CONTRIBUTING.md) — how to report bugs, suggest features, set up dev environment, coding conventions
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) — Contributor Covenant v2.1
- [SECURITY.md](SECURITY.md) — reporting vulnerabilities (email `support@mihaibuilds.com`, don't open public issues)
- [docs/threat-model.md](docs/threat-model.md) — what Memory Vault defends against, what it does not, and how to harden a deployment that goes beyond a single machine
- [Bug report template](.github/ISSUE_TEMPLATE/bug_report.yml) — includes `memory-vault diagnose` instructions
- [Feature request template](.github/ISSUE_TEMPLATE/feature_request.yml) — frame the problem before suggesting a solution

Single-maintainer project. PRs are reviewed when I have time. Big features should be discussed in an issue first.

---

## License

The core is **MIT licensed** — free forever. Everything that makes Memory Vault useful as a personal memory system (hybrid search, MCP integration, knowledge graph, dashboard, local LLM chat, Docker setup) will always be free and open source.

A PRO tier for teams and advanced features is planned.

---

## Credits

- **[@rivestack](https://x.com/rivestack)** — Postgres + pgvector tuning tips that landed in v1.0 (`maintenance_work_mem=1GB` for fast HNSW builds). More of his suggestions are on the list.
- **Beta testers** — the people who cloned, broke, and reported things during M1-M7
- **The open source giants this is built on** — PostgreSQL, pgvector, sentence-transformers, ONNX Runtime, spaCy, FastAPI, FastMCP, React, Cytoscape.js

---

## Acknowledgments

The [GitHub contributor list](https://github.com/MihaiBuilds/memory-vault/graphs/contributors) credits everyone whose code is in the repo. This section acknowledges reporters and diagnosticians whose insight shaped shipped work but doesn't appear in commit authorship.

- **Leonard Janke (lcjanke2020), working with GPT-5.6-Sol through OpenAI Codex** ([@lcj-codex-coder](https://github.com/lcj-codex-coder)) — 20+ issues reported across the v1.0.7–v1.0.10 window, spanning version-drift, MCP correctness, timezone handling, embedding-dimension validation, and knowledge-graph soft-delete semantics. Peer-tier diagnostics; every report came with a disposable-database reproduction.
- **[@git-pharos](https://github.com/git-pharos)** — diagnostic bundle in [#74](https://github.com/MihaiBuilds/memory-vault/issues/74) that exposed three underlying issues fixed in v1.0.7.
- **Rivestack** — the per-query `ef_search` knob and warming the vector index at start-up, both shipped in v1.5.0. Operational pgvector experience: the kind of default that is fine in a demo and wrong at scale.

Security reports and correctness findings are always credited by handle, plus any format the reporter specified — including tooling attribution where requested.

---

## Follow the Build

- Website: [mihaibuilds.com](https://mihaibuilds.com)
- Blog: [mihaibuilds.com/blog](https://mihaibuilds.com/blog)
- GitHub: [@MihaiBuilds](https://github.com/MihaiBuilds)
- X: [@mihaibuilds](https://x.com/mihaibuilds)

> Watch the repo to follow along.

# Threat model

This document states what Memory Vault protects, what it assumes about its
environment, and — importantly — what it does **not** defend against. It exists
so you can decide whether the default deployment fits your situation, and what
to change if it doesn't.

For reporting a vulnerability, supported versions, and disclosure policy, see
[SECURITY.md](../SECURITY.md).

You do not have to take the claims below on trust. The repository ships a
re-runnable pentest script that exercises the auth, input-validation and
injection defenses against a live instance — see
[Verifying the posture](#verifying-the-posture).

Memory Vault is a **single-tenant, self-hosted** application. That assumption
runs through every decision below. If your deployment breaks that assumption,
read [Deployments beyond the default model](#deployments-beyond-the-default-model).

---

## Who this is for

A developer or hobbyist running Memory Vault on their own machine, homelab, or
single-purpose VPS, where they control the host, the network, and who holds the
bearer tokens. The security boundary stops at the host's network.

If that describes your deployment, the defaults are built for you. If it does
not, the gap is documented rather than assumed away.

Memory contents are personal notes, conversation history, and project context —
sensitive to the operator, but not regulated data. Memory Vault is not built for
PHI, payment data, or anything carrying subject-access obligations.

---

## What you are protecting

The data in a Memory Vault instance is usually more sensitive than the sum of
its parts. Individually a note is a note; collectively, an instance is a
searchable index of what someone has been thinking about, working on, and
deciding, often over months.

| Asset | Where it lives | Why it matters |
| --- | --- | --- |
| Memory content | `chunks.content` in Postgres | The notes, documents and conversations themselves |
| Embeddings | `chunks.embedding` (pgvector) | Semantic content is partially recoverable from embeddings |
| Knowledge graph | `entities`, `entity_mentions`, `relationships` | Names, tools, projects and how they connect — a social/work graph |
| Query history | `query_log` | What was searched for and when, which can be as revealing as the content |
| API tokens | `api_tokens.token_hash` | SHA-256 hashes; the plaintext is shown once at creation and never stored |
| Database credentials | Environment variables | Full read/write access to everything above |

---

## Trust boundaries

There are four, and only the first two are enforced by Memory Vault itself.

**1 · Network → REST API.** Every route that touches memory requires a bearer
token. Four paths do not:

- `GET /api/health` — unauthenticated so container orchestrators can probe it
  without credentials. Returns status, version and the embedding model name.
- `/docs`, `/redoc`, `/openapi.json` — the interactive API documentation. These
  describe the API's shape; they expose no memory content, and every operation
  they document still requires a token to call. They are also exempt from rate
  limiting.

On a deployment reachable beyond your own machine, the documentation endpoints
tell an anonymous visitor exactly what the API offers. That is not a
vulnerability, but it is free reconnaissance — block them at your reverse proxy
if you would rather not publish it.

**2 · REST API → database.** The application holds one Postgres credential and
uses it for everything.

**3 · Host → container.** The images run as a non-root user (uid 10001) and the
shipped compose file gives them a read-only root filesystem, drops all Linux
capabilities, and sets `no-new-privileges`. Nothing is written inside the
container at runtime: the embedding model is baked in at build time, logs go to
a mounted volume, and streamed uploads go to a tmpfs. This narrows what a
process that escapes the application can do; it does not contain an attacker who
has the host.

**4 · Memory Vault → LLM endpoint.** Outbound only, to a URL the operator
supplies. Memory Vault does not restrict where that points; see
[Outbound requests to the LLM](#outbound-requests-to-the-llm).

---

## In scope — what Memory Vault defends against

| Attack | Defense |
| --- | --- |
| Unauthenticated access to memory | Bearer token required on every route that reads or writes memory (see the trust boundary above for the four that are open). Tokens are 32 random bytes from `secrets.token_urlsafe`, stored only as SHA-256 hashes, and can be given an expiry |
| Brute-force token guessing | Token entropy plus a rate limiter (120 req/min, configurable). A valid token has its own limit; every other caller (no token, or one that is not valid) shares the limit of its address, so a valid token keeps its own limit behind a proxy. Hash comparison uses `hmac.compare_digest` for constant-time behaviour |
| Stolen bearer token | Revoke with `memory-vault token revoke <prefix>`; revocation takes effect on the next request. `last_used_at` lets the operator audit suspicious tokens |
| SQL injection | All raw SQL uses `%s` parameter binding — no f-string substitution of user values. Pydantic validates every input at the API boundary; space names must match `^[a-z0-9][a-z0-9-]*$` |
| Path traversal in static file serving | `_safe_static_path()` sanitises with `os.path.commonpath` and `os.path.realpath`, and rejects malformed input before composition |
| XSS in the dashboard | React's default escaping; no `dangerouslySetInnerHTML`, no `eval`, no `new Function` anywhere in the web source |
| Denial of service via oversized inputs | Search queries capped at 8,000 characters; chat messages at 32,000; ingested text at 1,000,000; file uploads stream to disk and abort at 25 MB. A file with more than 100,000 headings, sections or messages is refused, and a chunk over 1,000,000 characters is cut. Names are read in parts of at most 10,000 characters, one part at a time, for at most 60 seconds per text or file chunk, with at most 100,000 links each. The total time of a large file and the number of long texts and large files that wait at once have **no limit**: someone with a token can still fill the memory or keep name reading busy. Request bodies are also limited per route (16 MB for JSON, 26 MB for one file, 101 MB for a batch of files), counted as they arrive when no length is declared. Requests need a valid token before the body is accepted |
| Stack-trace leakage in error responses | A global exception handler returns a generic 500 with no traceback; `psycopg.OperationalError` returns a generic 503, except the keyword index's refusal of a text with too many different words, which is a 422 with a sentence of its own. A fault in an MCP call answers with a general sentence, not the error's own text. At the default `LOG_LEVEL` the log gets the kind of error and its place, without the error's text; `LOG_LEVEL=DEBUG` adds the traceback. Lines are correlated by `X-Request-ID` |
| Credentials leaking via the diagnostic bundle | `memory-vault diagnose` redacts, in every file of the zip, bearer tokens, `mv_*` values, authorization headers, password/secret/api_key pairs, SQL `PASSWORD` values, some common kinds of key, addresses, and known sensitive environment variables. It does not add the computer's name and writes the home folder as `~`. This is a safety net, not a guarantee: read the bundle before sharing it |

---

## Out of scope — what Memory Vault does NOT defend against

Each of these is a deliberate boundary, not an oversight. Knowing where they sit
is what lets you decide whether the default deployment fits your situation.

**A stolen API token.** Tokens carry full access to every space in the instance.
There are no scopes and no per-space permissions. Treat a token as equivalent to
the whole database.

**Anyone with database access.** Memory content and embeddings are stored in
plaintext. There is no application-level encryption. Someone who can read the
Postgres volume can read everything. Use full-disk encryption on the host, or a
managed Postgres with encryption at rest.

**A malicious operator or a compromised host.** Out of scope by design — the
host's OS and administrator are the trust boundary.

**Multiple users on one instance.** There is no user model. Spaces are an
organisational convenience, **not a security boundary** — any valid token reads
and writes every space. Do not use spaces to separate different people's data.

**Content-based attacks on the LLM.** Text stored in memory is retrieved and
placed into LLM prompts. Memory Vault does not detect or neutralise prompt
injection. If you ingest untrusted content, that content can influence what the
model does when it is later recalled or listed. The MCP tool `list_memories`,
like `recall`, puts stored text in front of the model, and with
`include_forgotten` set that includes forgotten text.

**Malicious LLM output rendered in the dashboard.** Chat answers are plain text
rendered by React, with no HTML or JS execution path. If a future feature renders
LLM output as Markdown, that will need an explicit XSS review.

**Traffic interception.** The API speaks plain HTTP. There is no built-in TLS;
terminate it at a reverse proxy.

**Distributed denial of service.** The rate limiter is per-IP and in-memory. It
resets on restart and is trivially bypassed by a distributed source.

**Deletion recovering storage.** `forget` is a soft delete — the row is marked,
not removed, so the content remains in the database. A purge removes it for
good, together with the graph entities that no remaining memory mentions or links to,
and only a person starts one: `memory-vault purge-forgotten` on the
command line, or the opt-in scheduler (see "The scheduler" below), which keeps
at least 7 days of forgotten memories on a scheduled purge. The MCP tool
`purge_forgotten` deletes nothing: it counts the forgotten memories that match
and returns the command, so text an agent reads cannot delete a memory through
MCP. The search history (`query_log`) is not touched by a purge, so a text that
was searched for stays there until it is deleted by hand. A purge is permanent, and there is no command to restore a forgotten
memory today: un-forgetting a memory means editing the database by hand. Tracked in issue #74.

---

## The scheduler

`memory-vault scheduler` is an opt-in, separate, long-running process. It is
off unless you start it (in Docker, with `docker compose --profile scheduler
up`), and it does nothing until you add a schedule.

- **What it can do.** Two operations of Memory Vault's own, from a fixed list:
  `purge-forgotten` and `warm-index`. No shell, no outbound request and no
  user-written code. A schedule row names an operation; it cannot name
  anything else, and its arguments are checked when it is added and again each
  time it fires.
- **Deletion has a floor.** A scheduled purge keeps at least 7 days of
  forgotten memories, with no option to lower it, so a mistaken `forget` can
  be noticed before it is gone for good. There is no command to restore a
  forgotten memory today, so noticing it means editing the database by hand.
  Each run records its time, status and counts on the schedule row, and logs
  one line.
- **Who can create a schedule.** Schedules are created from the command line
  only. There is no REST or MCP route to add one, so text an agent reads
  cannot set up deletion that keeps running after the session ends.
- **What this does not stop.** The scheduler holds the same database
  credential as the API, so anyone holding that credential can write the
  `schedules` table, just as they can already delete chunks. The
  command-line-only rule limits the interface, not the database permission.
  The readonly role can read the table and cannot write it.
- **What an agent can still do about deletion.** No MCP tool deletes a memory
  for good, but three things are still possible:
  - An agent can still `forget` memories. They stay in the database, and a
    later purge, a scheduled one included, deletes them for good. There is no
    command to restore a forgotten memory today.
  - An agent that also has a shell, with Memory Vault installed or Docker
    rights, can run `memory-vault purge-forgotten --older-than 0` itself. The
    command asks for no confirmation and no token, only the database settings,
    whose defaults are the compose ones. The MCP reply names the command and
    tells the agent not to run it, but that is guidance, not a control. If you
    give an agent a shell, block that command in its own permission settings.
  - An agent steered by injected text can `forget` good memories, call
    `purge_forgotten` with 0 days, and ask you to run the command it returns.
    You see a count, not which memories match, and no shell is needed.
    `list_memories` with `include_forgotten` set shows which memories are
    forgotten, but not when each one was, and there is no command to preview a
    purge today.
- **A hung statement.** Every connection the scheduler opens gives up on a
  statement after 10 minutes, so one hung operation cannot hold the loop for
  good. The limit is set on the connection and does not cover a dead network
  connection that the client cannot tell is dead. A purge that hits the limit
  rolls back completely and fails again on each run until someone purges by
  hand.
- **What the log holds.** Error text is stored and logged with secrets hidden
  (passwords, tokens, authorization headers, connection strings), and schedule
  names are written escaped. At the default `LOG_LEVEL=INFO` no traceback is
  written. **`LOG_LEVEL=DEBUG` makes the scheduler write full tracebacks, with
  unredacted error text, to its log file.** Use it to debug and turn it off
  again; the log file sits on a volume the app shares. The shared database
  helpers follow the same rule: the SQL and the exception class at the default
  level, the traceback only at DEBUG. The API and MCP paths log the kind of
  error and its place at the default level, without the error's text; errors at
  start, while connecting and while loading the embedding model, and the lines of
  the web server and the database driver, keep their words, with secrets hidden.
  A log written with DEBUG can hold stored text and secrets.
- **One scheduler.** It holds a database lock, so a second one exits. If it
  loses the lock connection it exits with an error rather than carry on.
- **The Docker service** publishes no port, runs no migrations, carries no
  migration credential, and is hardened like the app container (read-only
  filesystem, no capabilities, no new privileges).

---

## Outbound requests to the LLM

The chat endpoints accept an `llm_url` and send requests to it. **This is a
product feature, not an oversight**: it is what lets you point Memory Vault at
your own LM Studio, Ollama, or any OpenAI-compatible endpoint. Memory Vault
deliberately does not allow-list that URL, because doing so would break the
configurability that makes it useful.

What the address may look like is limited. An `llm_url` that holds `@`, `?`,
`#`, a backslash, white space or a control character, or is longer than 2,048
characters, is refused with a 422. The address is not repeated in an error or
in the log. In an error text that the model server sends, the address and its
host and port are hidden, as the key is.

The consequence is honest: on a deployment where an attacker can reach the API
with a valid token, that request can be aimed at any address the container can
reach — including link-local metadata endpoints such as `169.254.169.254` on
cloud instances.

Under the single-tenant model this grants no access the caller did not already
have, because anyone holding a valid token is already the operator. That
reasoning holds exactly as long as the token does: **a leaked token turns this
into a request-forgery primitive against whatever the container can reach.**
That is the real risk, and it is why the token hygiene and egress guidance below
are not optional on an exposed host. **The correct mitigation is at the network
layer, not in the application.**

Static analysis flags this pattern (CodeQL `py/partial-ssrf`). Those alerts are
dismissed as "won't fix" with this rationale rather than being suppressed
silently — the behaviour is intended and documented here.

Separately, CodeQL reports `py/path-injection` against the static-file handler.
Those are dismissed as false positives on different grounds: the sanitiser
described in the in-scope table above is CodeQL's own recommended pattern. That
one is a defended path, not an accepted risk.

---

## Deployments beyond the default model

The default model assumes the operator is the only user, on their own machine,
LAN, or single-tenant VM. If you are running on a publicly reachable host, a
shared network, or a segment with sensitive internal services, apply the
following.

### API token hygiene

- Issue one token per client rather than sharing a single token.
- Store tokens in a secret manager or an environment file with restricted
  permissions — never in shell history or a committed `.env`.
- Rotate on a schedule you actually keep, and immediately on suspected exposure:
  `memory-vault token create <name>`, update the client, then
  `memory-vault token revoke <prefix>`.
- `memory-vault token list` shows `last_used_at` — use it to find tokens that can
  be revoked.
- Give tokens an expiry rather than relying on remembering to revoke them:
  `memory-vault token create ci --expires-in-days 90`. A token issued without one
  never lapses.

### Network scoping

- Bind to `127.0.0.1` and reach it through a reverse proxy, rather than exposing
  `0.0.0.0:8000` directly. In `docker-compose.yml`, publish as
  `"127.0.0.1:8000:8000"`.
- The default compose file publishes Postgres on `127.0.0.1:5432`, this machine
  only. Before v1.8.0 it published the port on every interface, with the
  published default password. To reach the database from another machine on
  purpose, change the address on the `db` service's `ports:` line, and set your
  own password first. On any host that is not your own workstation, remove the
  port mapping — the application reaches the database over the compose network
  and does not need it.
- A port published on `127.0.0.1` is not fully private on an old Docker Engine.
  Before 28.0.0, hosts on the same network segment can reach ports published to
  localhost. Docker 28.3.3 (CVE-2025-54388) also fixes published ports
  becoming reachable from the local network after a firewalld reload, even when
  they were meant for loopback only. Use Docker Engine 28.3.3 or later.
- Restrict `API_CORS_ORIGINS` to the origins you actually serve. The default is
  `*`, which suits local use and is too permissive for a public host.
- With login off (`API_AUTH_ENABLED=false`), publish the port on `127.0.0.1` only
  and use it only on a machine that no one else can reach. The server then
  answers only to the names `localhost`, `127.0.0.1` and `[::1]` (and names you
  list), accepts a request that carries an `Origin` header only from its own
  page or an origin listed in `API_CORS_ORIGINS`, and never sends
  `Access-Control-Allow-Origin: *`; `*` counts as no origin in that mode. Other
  devices that can reach the port can still use it, which is why the port line
  matters. MCP over HTTP always needs a token and keeps its own host and origin
  checks.

### Outbound network policy

For deployments where the API is publicly reachable, block egress to link-local
and internal ranges at the firewall or container network layer — in particular
`169.254.169.254` on cloud providers. This is the correct mitigation for the
`llm_url` behaviour described above.

### TLS termination

Put a reverse proxy (nginx, Caddy, Traefik) in front and terminate TLS there.
Bearer tokens travel in the `Authorization` header; over plain HTTP on an
untrusted network they are readable in transit.

### Rate limiting

The built-in limiter is per-process and in-memory, sized for a single-tenant box.
A valid token is counted on its own; every other request is counted against the
address it came from, and behind a reverse proxy that is the proxy's address.
`API_RATE_LIMIT_PER_MIN` must be 1 or more, and the server will not start with a
lower value. On a public deployment, rate-limit at the proxy layer instead, where
it survives restarts, sees all workers and sees the real client address. A proxy
limit also bounds the work per request. The dashboard page and its files are not
counted by the built-in limiter.

### Database credentials

Change the default `memory_vault` / `memory_vault` credentials in
`docker-compose.yml`. They are convenient defaults for local use and unsuitable
anywhere else.

### Least-privilege database roles

By default one database user both creates the schema at start-up and serves
every request, so anything reaching that connection has rights to change or drop
your data. Migrations define three group roles you can adopt to narrow that:

| Role | Rights |
| --- | --- |
| `memory_vault_app` | `SELECT`/`INSERT`/`UPDATE`/`DELETE`. No schema changes |
| `memory_vault_readonly` | `SELECT` only — for dashboards, backups, and ad-hoc psql |
| `memory_vault_migrator` | Schema changes, used only while migrations run |

They are group roles with no login of their own, so nothing changes until you
opt in.

**The split is for an install that has already started once**, with the single
database user the compose file ships with. That first start creates the tables
and the three group roles. On an empty database the roles do not exist yet and
a login that only belongs to a group cannot create the tables, so do not set
the split up before the first start.

To adopt it, start Memory Vault once as shipped, then run the steps below once,
as the bootstrap user (`memory_vault` in the compose file), for example with
`docker compose exec db psql -U memory_vault -d memory_vault`.

**1. Create two login roles and grant each one group:**

```sql
CREATE ROLE memory_vault_app_login LOGIN PASSWORD 'change_me';
GRANT memory_vault_app TO memory_vault_app_login;

CREATE ROLE memory_vault_migrate LOGIN PASSWORD 'change_me_too';
GRANT memory_vault_migrator TO memory_vault_migrate;
```

Replace `change_me` and `change_me_too` with your own passwords. To set one
without leaving it in a command history, leave `PASSWORD` out and run
`\password <role>` in psql instead.

**2. Hand the existing tables to the migrator, once.** The first start made them
as the bootstrap user, and only an owner can change a table, so without this
step the first later migration that changes a table fails with "must be owner".
The second part makes tables the migrator creates from now on readable and
writable by the app role, and readable by the read-only role:

```sql
DO $$
DECLARE r record;
BEGIN
  FOR r IN
    SELECT format('ALTER TABLE %I.%I OWNER TO memory_vault_migrate', schemaname, tablename) AS cmd
      FROM pg_tables WHERE schemaname = 'public'
    UNION ALL
    SELECT format('ALTER VIEW %I.%I OWNER TO memory_vault_migrate', schemaname, viewname)
      FROM pg_views WHERE schemaname = 'public'
    UNION ALL
    SELECT format('ALTER FUNCTION %s OWNER TO memory_vault_migrate', p.oid::regprocedure)
      FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname = 'public'
       AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
  LOOP
    EXECUTE r.cmd;
  END LOOP;
END $$;

ALTER DEFAULT PRIVILEGES FOR ROLE memory_vault_migrate IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO memory_vault_app;
ALTER DEFAULT PRIVILEGES FOR ROLE memory_vault_migrate IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO memory_vault_app;
ALTER DEFAULT PRIVILEGES FOR ROLE memory_vault_migrate IN SCHEMA public
    GRANT SELECT ON TABLES TO memory_vault_readonly;
ALTER DEFAULT PRIVILEGES FOR ROLE memory_vault_migrate IN SCHEMA public
    GRANT SELECT ON SEQUENCES TO memory_vault_readonly;
```

**3. Point the application at the app role** and give it the migrator
credentials for migrations only. Change `DB_USER` and `DB_PASSWORD` in the
shared block at the top of `docker-compose.yml` (the scheduler needs the same
login), and uncomment the two migration lines in the `app` service:

```yaml
DB_USER: memory_vault_app_login
DB_PASSWORD: change_me
DB_MIGRATION_USER: memory_vault_migrate
DB_MIGRATION_PASSWORD: change_me_too
```

Then run `docker compose up -d` again. With `DB_MIGRATION_USER` unset,
migrations run as `DB_USER` — the single-role setup, unchanged.

**4. Change the first user's password.** Before you do, point everything else
that logs in as the first user at the app login (`memory_vault_app_login` and
its password): the MCP client settings in the README (`DB_USER` and
`DB_PASSWORD` in the `env` block, or in the `docker run` line) and any `.env`
used by commands you run on the host. They stop working once the password
changes. The MCP server runs no migrations, so the app login is enough for it.

The bootstrap user (`memory_vault`)
keeps the published default password and stays a superuser, so until its
password changes, anyone who can reach the database port can still use it and
the split protects little. In psql, as that user, run `\password memory_vault`.
`POSTGRES_PASSWORD` in the compose file only counts when the database is first
created, so changing it there does nothing for an existing database. The
application no longer uses this login after step 3, and the backup commands
in the README, which run inside the container, still work.

Without step 2, the migrations that ship today still run, but the first one
that changes a table will not, and a table created by a role other than the
migrator does not carry the default privileges for the app and read-only roles
(the privileges in the migration that defines the roles belong to the user that
ran it, not to the migrator). Run all later migrations as the migrator.

**The read-only role and backups.** The role reads every table, so it can read
the token hashes (not the tokens), token names and prefixes, and the search
history in `query_log`; treat a login that has it like the database itself.
`pg_dump` also needs to read the sequences, which the migration does not grant.
Run this once, as the bootstrap user, before you dump as the read-only role:

```sql
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO memory_vault_readonly;
```

Then dump with that login. Inside the database container the official image
trusts local connections (the socket and `127.0.0.1`), so this does not ask for
a password, and the login's own password only matters for connections from
outside the container:

```bash
(umask 077; docker compose exec -T db pg_dump -U <your read-only login> -Fc memory_vault > memory_vault.dump)
```

**After a restore on a new database,** the group roles do not exist, because
the migration that creates them is already recorded as run, and a dump holds
the grants but not the roles. Create them before restoring (`CREATE ROLE
memory_vault_app NOLOGIN;`, and the same for `memory_vault_readonly` and
`memory_vault_migrator`), then the logins above.

---

## Verifying the posture

The repository ships a re-runnable curl-based pentest at
[`scripts/security-pentest.sh`](../scripts/security-pentest.sh), covering auth
rejection paths, input validation, injection patterns (SQL, Unicode RTL-override
in space names, path traversal in upload filenames), and rate limiting.

```bash
docker compose up -d
TOKEN=$(docker compose exec -T app memory-vault token create pentest | awk '$1 == "Token:" {print $2}')
API_URL=http://localhost:8000 API_TOKEN="$TOKEN" bash scripts/security-pentest.sh
docker compose exec -T app memory-vault token revoke "${TOKEN:0:11}"
```

Static analysis and dependency health in CI:

- **CodeQL** ([.github/workflows/codeql.yml](../.github/workflows/codeql.yml)) —
  security-extended query pack, Python and TypeScript, on push, PR, and weekly.
- **Dependabot** ([.github/dependabot.yml](../.github/dependabot.yml)) — weekly
  checks on Python, npm, GitHub Actions, and Docker base images.
- **Bandit** and **npm audit** — run before each release.

---

## Known gaps

Recorded here rather than left implicit. These are accepted, not hidden.

| Gap | Status |
| --- | --- |
| Containers run as root | Closed — non-root (uid 10001), read-only rootfs, all capabilities dropped |
| One database role for both migrations and runtime | Still the default; opt-in roles available (see above) |
| API tokens never expire | Closed — `memory-vault token create --expires-in-days N`; tokens without an expiry still never lapse |
| No per-space or per-scope token permissions | Not planned — spaces are not a security boundary |
| Memory content stored unencrypted | Not planned — disk encryption is the operator's responsibility |
| `forget` does not reclaim storage | Tracked in issue #74 |
| No TLS in the application | Not planned — terminate at a proxy |
| No external penetration audit | Single-maintainer project; revisit when there is budget |

This table is updated as gaps close; check the version you are running.

"""
CLI entrypoint — memory-vault command with subcommands.

Usage:
    memory-vault ingest <file> [--space default]
    memory-vault search <query> [--space default] [--limit 5]
    memory-vault status
    memory-vault migrate
    memory-vault api
    memory-vault token create <name>
    memory-vault token revoke <prefix>
    memory-vault token list
    memory-vault schedule add <name> --cron "<5 fields>" --op <operation> [--older-than N]
    memory-vault schedule list
    memory-vault schedule remove <name>
    memory-vault scheduler
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sys

from memory_vault.logging_config import configure_logging
from memory_vault.redaction import redact_secrets
from memory_vault.services.maintenance import WARM_INDEX_SQL  # noqa: F401  (tests read it from here)

configure_logging()

# The longest a token may live, in days (ten years): the same upper bound the
# scheduler uses for a purge age. A larger value cannot be stored as a date
# that every client can read.
MAX_TOKEN_EXPIRY_DAYS = 3650

# The range of `search --limit`, the same as the REST search and MCP `recall`.
SEARCH_LIMIT_MIN = 1
SEARCH_LIMIT_MAX = 50

# A memory that is not forgotten, as `/api/spaces` counts them. For chunks `c`.
_NOT_FORGOTTEN = "c.importance > 0 AND (c.metadata->>'forgotten')::boolean IS NOT TRUE"

# What a server says while it cannot take connections yet.
_STILL_STARTING = re.compile(
    r"the database system is (starting up|in recovery mode|not yet accepting connections)"
)
# What the client says when no server answered at all.
_NOT_REACHED = re.compile(
    r"(?i)refused|timeout|timed out|failed to resolve|could not translate|no route|unreachable"
    r"|no answer"
)


def _refuse(problem: str | None) -> None:
    """End with `problem` as the one line of output, when there is one."""
    if problem:
        print(problem)
        sys.exit(1)


def one_line(value: object) -> str:
    """Return `value` as one line that is safe to print: no secrets, no control characters."""
    from memory_vault.scheduler.schedules import printable

    first, *rest = redact_secrets(str(value)).splitlines() or [""]
    # Continuation lines of an error are indented; a value keeps its own spaces.
    joined = " ".join([first, *(line.lstrip() for line in rest)])
    return printable(joined.replace("\t", " "))


def _database_error_line(error) -> str:
    """The last line when the database cannot be used at start.

    Built from the single settings, never from the connection string. The words
    of the error only decide which settings to name: a server may answer in any
    language, and then every login setting is named.
    """
    prefix = "DB_MIGRATION_" if error.migration_login else "DB_"
    login = (f"{prefix}USER", f"{prefix}PASSWORD")
    words = error.server_words

    if _STILL_STARTING.search(words):
        advice = "The database is still starting. Try again once it is ready."
    else:
        if "password authentication failed" in words or "no password supplied" in words:
            check = login
        elif re.search(r'database ".*" does not exist', words):
            check = ("DB_NAME",)
        elif re.search(r'role ".*" (does not exist|is not permitted to log in)', words):
            check = login[:1]
        elif _NOT_REACHED.search(words):
            check = ("DB_HOST", "DB_PORT")
        else:
            check = ("DB_HOST", "DB_PORT", "DB_NAME", *login)
        listed = ", ".join(check[:-1])
        advice = f"Check {f'{listed} and ' if listed else ''}{check[-1]}."

    reason = one_line(words)
    if not reason.endswith((".", "!", "?")):
        reason += "."
    return (
        f"ERROR: Cannot use the database: host {one_line(error.host)}, port {error.port}, "
        f"database {one_line(error.database)}, user {one_line(error.user)}. "
        f"Reason: {reason} {advice}"
    )


def _fail(line: str) -> None:
    """End with `line` as the last line of the output."""
    # What was printed before is still in the buffer when stdout is a pipe.
    sys.stdout.flush()
    print(line, file=sys.stderr, flush=True)
    sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="memory-vault",
        description="Memory Vault — local AI memory system",
    )
    sub = parser.add_subparsers(dest="command")

    # ingest
    p_ingest = sub.add_parser("ingest", help="Ingest a file into memory")
    p_ingest.add_argument("file", help="Path to file to ingest")
    p_ingest.add_argument("--space", default="default", help="Memory space name")

    # search
    p_search = sub.add_parser("search", help="Search memories")
    p_search.add_argument("query", help="Search query")
    p_search.add_argument("--space", default=None, help="Filter by space name")
    p_search.add_argument("--limit", type=int, default=5, help="Max results")

    # status
    sub.add_parser("status", help="Show system status")

    # migrate
    sub.add_parser("migrate", help="Run database migrations")

    # warm-index
    sub.add_parser(
        "warm-index",
        help="Touch the vector index so the first real search does not page it in",
    )

    # purge-forgotten
    p_purge = sub.add_parser(
        "purge-forgotten",
        help="Permanently delete memories forgotten more than N days ago",
    )
    p_purge.add_argument(
        "--older-than",
        type=int,
        default=30,
        metavar="DAYS",
        help="Only purge memories forgotten at least this many days ago (default: 30)",
    )

    # mcp
    sub.add_parser("mcp", help="Start the MCP server (stdio transport)")

    # api
    sub.add_parser("api", help="Start the REST API server (uvicorn)")

    # token
    p_token = sub.add_parser("token", help="Manage API tokens")
    token_sub = p_token.add_subparsers(dest="token_cmd")

    p_tok_create = token_sub.add_parser("create", help="Create a new API token")
    p_tok_create.add_argument("name", help="A friendly name for the token")
    p_tok_create.add_argument(
        "--expires-in-days",
        type=int,
        default=None,
        metavar="N",
        help="Expire the token after N days (default: never expires)",
    )

    p_tok_revoke = token_sub.add_parser("revoke", help="Revoke a token by prefix")
    p_tok_revoke.add_argument("prefix", help="Token prefix (first 11 chars)")

    token_sub.add_parser("list", help="List existing tokens")

    # space
    p_space = sub.add_parser("space", help="Manage memory spaces")
    space_sub = p_space.add_subparsers(dest="space_cmd")

    p_space_create = space_sub.add_parser("create", help="Create a new memory space")
    p_space_create.add_argument("name", help="Space name (lowercase, hyphens allowed)")
    p_space_create.add_argument("--description", default=None, help="Optional description")

    space_sub.add_parser("list", help="List existing spaces")

    # schedule
    p_schedule = sub.add_parser(
        "schedule",
        help="Manage schedules for the opt-in scheduler (UTC, 5-field cron)",
    )
    schedule_sub = p_schedule.add_subparsers(dest="schedule_cmd")

    p_sched_add = schedule_sub.add_parser("add", help="Add a schedule")
    p_sched_add.add_argument("name", help="Schedule name (lowercase, digits, hyphens; max 64)")
    p_sched_add.add_argument("--cron", required=True, help='Five fields, UTC, e.g. "0 3 * * *"')
    p_sched_add.add_argument(
        "--op",
        required=True,
        help="Operation to run: purge-forgotten or warm-index",
    )
    p_sched_add.add_argument(
        "--older-than",
        default=None,
        metavar="DAYS",
        help="purge-forgotten only: purge memories forgotten at least this many days ago "
        "(7 to 3650, default 30)",
    )

    schedule_sub.add_parser("list", help="List schedules")

    p_sched_remove = schedule_sub.add_parser("remove", help="Remove a schedule")
    p_sched_remove.add_argument("name", help="Schedule name")

    # scheduler
    sub.add_parser(
        "scheduler",
        help="Run the scheduler: fires due schedules until stopped (off unless you start it)",
    )

    # diagnose
    p_diag = sub.add_parser(
        "diagnose",
        help="Bundle logs + status + config into a redacted zip for bug reports",
    )
    p_diag.add_argument(
        "--out-dir",
        default=None,
        help=(
            "Directory to write the zip into (default: current directory, or the "
            "log file's folder if that can't be written to)"
        ),
    )

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    from memory_vault.models.db import DatabaseUnavailable

    try:
        _run_command(args, p_token, p_space, p_schedule)
    except DatabaseUnavailable as exc:
        _fail(_database_error_line(exc))


def _run_command(args, p_token, p_space, p_schedule) -> None:
    if args.command == "migrate":
        asyncio.run(_cmd_migrate())
    elif args.command == "warm-index":
        asyncio.run(_cmd_warm_index())
    elif args.command == "purge-forgotten":
        asyncio.run(_cmd_purge_forgotten(args.older_than))
    elif args.command == "ingest":
        asyncio.run(_cmd_ingest(args.file, args.space))
    elif args.command == "search":
        asyncio.run(_cmd_search(args.query, args.space, args.limit))
    elif args.command == "status":
        asyncio.run(_cmd_status())
    elif args.command == "mcp":
        from memory_vault.mcp.server import main as mcp_main

        mcp_main()
    elif args.command == "api":
        _cmd_api()
    elif args.command == "token":
        if not args.token_cmd:
            p_token.print_help()
            sys.exit(1)
        asyncio.run(_cmd_token(args))
    elif args.command == "space":
        if not args.space_cmd:
            p_space.print_help()
            sys.exit(1)
        asyncio.run(_cmd_space(args))
    elif args.command == "schedule":
        if not args.schedule_cmd:
            p_schedule.print_help()
            sys.exit(1)
        asyncio.run(_cmd_schedule(args))
    elif args.command == "scheduler":
        sys.exit(asyncio.run(_cmd_scheduler()))
    elif args.command == "diagnose":
        from pathlib import Path

        from memory_vault.diagnose import cli_diagnose

        cli_diagnose(Path(args.out_dir) if args.out_dir else None)


def _cmd_api() -> None:
    """Serve the API. A database that can't be used at start ends like elsewhere."""
    from memory_vault.api.server import main as api_main
    from memory_vault.models import db

    # Uvicorn would log such a start as a traceback and a line of its own.
    logging.getLogger("uvicorn.error").addFilter(lambda _record: db.start_failure is None)
    try:
        api_main()
    except SystemExit:
        if db.start_failure is None:
            raise
        raise db.start_failure from None


async def _cmd_warm_index() -> None:
    """Run one nearest-neighbour query so the HNSW index is paged in.

    Without this the first real search after a start pays to read the index off
    disk, which on a large corpus is the slowest query anyone will run — and it
    lands on a user rather than on start-up.

    A KNN query is used rather than `pg_prewarm`, which is available in the
    pgvector image but not installed: using it would mean CREATE EXTENSION,
    which the least-privilege application role cannot do. This needs no
    privileges beyond the SELECT the app already has.

    Never fails the caller. Warming is an optimisation, and a container that
    refuses to start because an optimisation did not work is worse than a
    slightly slow first query. `scripts/start.sh` relies on that.
    """
    from memory_vault.models.db import close_pool, init_pool
    from memory_vault.services.maintenance import warm_index

    try:
        await init_pool()
    except Exception as e:
        print(f"Index warm-up skipped (database unavailable): {e}")
        return

    try:
        elapsed_ms = await warm_index()
        print(f"Vector index warmed in {elapsed_ms} ms.")
    except Exception as e:
        print(f"Index warm-up skipped: {e}")
    finally:
        await close_pool()


async def _cmd_purge_forgotten(older_than_days: int) -> None:
    """Permanently delete memories forgotten more than `older_than_days` ago.

    This is where a person deletes forgotten memories. The MCP tool of the same
    name only counts them and prints this command; it never deletes. It is also
    here so an operator can schedule it — their cron, their retention policy,
    their machine. Memory Vault runs no
    timer unless you start one (`memory-vault scheduler`, off by default, and
    a scheduled purge keeps at least 7 days); deleting someone's notes should
    be something they asked for, not something that happens while they are
    not looking.
    """
    from memory_vault.models.db import close_pool, init_pool
    from memory_vault.services.maintenance import purge_forgotten_memories

    if older_than_days < 0:
        print("--older-than cannot be negative.")
        sys.exit(1)

    await init_pool()
    try:
        try:
            result = await purge_forgotten_memories(older_than_days)
        except Exception as e:
            print(f"Purge failed: {e}")
            sys.exit(1)
        print(
            f"Purged {result['purged']} memory(ies) forgotten more than "
            f"{older_than_days} day(s) ago. {result['remaining']} forgotten "
            f"memory(ies) remain."
        )
    finally:
        await close_pool()


async def _cmd_migrate() -> None:
    from memory_vault.config import settings
    from memory_vault.models.db import (
        MigrationLockTimeout,
        close_pool,
        init_pool,
        run_migrations,
    )

    # Migrations are the only path that needs DDL rights. When
    # DB_MIGRATION_USER is unset this is the same credential as the runtime
    # one, which is what every single-role deployment already does.
    if settings.db_migration_user:
        print(f"Applying migrations as: {settings.db_migration_user}", flush=True)
    await init_pool(conninfo=settings.migration_database_url)
    try:
        await run_migrations()
    except MigrationLockTimeout as e:
        await close_pool()
        who = f" (database process {e.pid})" if e.pid is not None else ""
        _fail(
            f"ERROR: Another migration{who} made no progress for {e.seconds} seconds. "
            "Let it finish or stop it, then start again."
        )
    await close_pool()
    print("Migrations complete.")


async def _cmd_ingest(file_path: str, space: str) -> None:
    from pathlib import Path

    from memory_vault.input_checks import unstorable
    from memory_vault.models.db import close_pool, fetch_one, init_pool
    from memory_vault.scheduler.schedules import printable
    from memory_vault.services.ingestion import IngestionPipeline

    _refuse(unstorable("--space", space))

    path = Path(file_path)
    if not path.exists():
        print(f"File not found: {file_path}")
        sys.exit(1)

    await init_pool()

    row = await fetch_one("SELECT id FROM memory_spaces WHERE name = %s", (space,))
    if not row:
        print(f"Unknown space: {printable(space)}")
        await close_pool()
        sys.exit(1)

    space_id = row["id"]
    pipeline = IngestionPipeline(max_workers=1)
    pipeline.enqueue(str(path.resolve()), space_id)
    stats = await pipeline.run_all()

    await close_pool()
    print(f"Ingested: {stats.chunks_created} chunks created, {stats.failed} failed")
    for added in stats.notes:
        print(added)
    if stats.failed > 0:
        for err in stats.errors:
            print(f"  {err}")
        sys.exit(1)


async def _cmd_search(query: str, space: str | None, limit: int) -> None:
    from memory_vault.input_checks import space_filter
    from memory_vault.models.db import close_pool, init_pool
    from memory_vault.scheduler.schedules import printable
    from memory_vault.services.search import (
        clean_query_text,
        hybrid_search,
        log_query,
        resolve_space_names,
    )

    if not SEARCH_LIMIT_MIN <= limit <= SEARCH_LIMIT_MAX:
        print(f"--limit must be between {SEARCH_LIMIT_MIN} and {SEARCH_LIMIT_MAX}, got {limit}.")
        sys.exit(1)

    _refuse(space_filter("--space", space))

    # A byte that is not valid UTF-8 in argv arrives as a lone surrogate, which
    # cannot be searched for or printed.
    query = clean_query_text(query)

    await init_pool()

    space_ids: list[int] | None = None
    if space is not None:
        space_ids, unknown = await resolve_space_names([space])
        for name in unknown:
            print(f"Unknown space: {printable(name)}", file=sys.stderr)
    results, variations, elapsed_ms = await hybrid_search(
        query,
        space_ids=space_ids,
        limit=limit,
    )
    # Counted in the search statistics; the text of the search is not stored.
    await log_query("", space_ids or None, results, elapsed_ms)

    await close_pool()

    print(f'\nSearch: "{query}"')
    print(f"Variations: {variations}")
    print(f"Results: {len(results)} ({elapsed_ms}ms)\n")

    for i, r in enumerate(results, 1):
        # Stored text goes through printable(): a memory, its source or a space
        # name can hold terminal escape sequences.
        print(
            f"  [{i}] {r.similarity:.4f}  [{printable(r.space)}]  {printable(r.source or 'unknown')}"
        )
        # Show first 200 chars of content
        preview = r.content[:200].replace("\n", " ")
        if len(r.content) > 200:
            preview += "..."
        print(f"      {printable(preview)}")
        print()


async def _cmd_token(args) -> None:
    from memory_vault.api.deps import create_token, revoke_token
    from memory_vault.models.db import close_pool, fetch_all, init_pool
    from memory_vault.scheduler.schedules import printable

    if args.token_cmd == "create":
        expires_in_days = getattr(args, "expires_in_days", None)
        if expires_in_days is not None and not 1 <= expires_in_days <= MAX_TOKEN_EXPIRY_DAYS:
            print(f"--expires-in-days must be between 1 and {MAX_TOKEN_EXPIRY_DAYS}.")
            sys.exit(1)

    await init_pool()
    try:
        if args.token_cmd == "create":
            plaintext = await create_token(args.name, expires_in_days)
            print("")
            print("  Token created. Copy it now — it will NOT be shown again.")
            print("")
            print(f"  Name:  {printable(args.name)}")
            print(f"  Token: {plaintext}")
            if expires_in_days is not None:
                print(f"  Expires: in {expires_in_days} day{'s' if expires_in_days != 1 else ''}")
            print("")
            print("  Use it with: Authorization: Bearer <token>")
            print("")
        elif args.token_cmd == "revoke":
            ok = await revoke_token(args.prefix)
            if ok:
                print(f"Token revoked: {args.prefix}")
            else:
                print(f"No active token with prefix: {args.prefix}")
                sys.exit(1)
        elif args.token_cmd == "list":
            # The dates are formatted by the database: a date past the year 9999
            # (one inserted by SQL, or by an older version without a cap) cannot
            # be turned into a Python datetime, and one such row used to make
            # this list fail for every token.
            rows = await fetch_all(
                """SELECT name, token_prefix,
                          to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_text,
                          to_char(expires_at, 'YYYY-MM-DD HH24:MI:SS') AS expires_text,
                          (revoked_at IS NOT NULL) AS is_revoked,
                          (expires_at IS NOT NULL AND expires_at <= now()) AS is_expired
                   FROM api_tokens ORDER BY created_at DESC"""
            )
            if not rows:
                print("No tokens yet. Create one with: memory-vault token create <name>")
                return
            print(f"{'NAME':<20} {'PREFIX':<14} {'CREATED':<22} {'EXPIRES':<22} {'STATUS'}")
            for r in rows:
                # Revoked wins over expired: revocation is a decision someone
                # made, expiry is just time passing.
                if r["is_revoked"]:
                    status_txt = "revoked"
                elif r["is_expired"]:
                    status_txt = "expired"
                else:
                    status_txt = "active"
                created = r["created_text"] or "-"
                expires = r["expires_text"] or "never"
                # Stored text goes through printable(), as in `space list`: a
                # name can hold terminal escapes and line breaks.
                print(
                    f"{printable(r['name']):<20} {printable(r['token_prefix']):<14} "
                    f"{created:<22} {expires:<22} {status_txt}"
                )
    finally:
        await close_pool()


async def _cmd_space(args) -> None:
    from memory_vault.input_checks import unstorable
    from memory_vault.models.db import close_pool, execute_query, fetch_all, fetch_one, init_pool
    from memory_vault.scheduler.schedules import printable
    from memory_vault.services.spaces import InvalidSpaceName, validate_space_name

    if args.space_cmd == "create":
        _refuse(unstorable("--description", args.description))

    await init_pool()
    try:
        if args.space_cmd == "create":
            name = args.name
            # The same check as the API and MCP: the whole name must match, and
            # a reserved name is refused.
            try:
                validate_space_name(name)
            except InvalidSpaceName as e:
                print(f"Invalid space name: {printable(e)}")
                sys.exit(1)
            existing = await fetch_one("SELECT 1 FROM memory_spaces WHERE name = %s", (name,))
            if existing:
                print(f"Space already exists: {printable(name)}")
                sys.exit(1)
            await execute_query(
                "INSERT INTO memory_spaces (name, description) VALUES (%s, %s)",
                (name, args.description),
            )
            print(f"Space created: {printable(name)}")
        elif args.space_cmd == "list":
            rows = await fetch_all(
                f"""SELECT ms.name, ms.description, count(c.id) AS chunks
                   FROM memory_spaces ms
                   LEFT JOIN chunks c ON c.space_id = ms.id AND {_NOT_FORGOTTEN}
                   GROUP BY ms.id, ms.name, ms.description
                   ORDER BY ms.name"""  # nosec B608
            )
            if not rows:
                print("No spaces yet.")
                return
            print(f"{'NAME':<20} {'CHUNKS':<8} DESCRIPTION")
            for r in rows:
                print(
                    f"{printable(r['name']):<20} {r['chunks']:<8} "
                    f"{printable(r['description'] or '')}"
                )
    finally:
        await close_pool()


def _format_schedule_result(result) -> str:
    from memory_vault.scheduler.schedules import printable

    if not result:
        return "-"
    if not isinstance(result, dict):
        return printable(result)
    return printable(" ".join(f"{k}={v}" for k, v in result.items() if k != "success"))


async def _cmd_schedule(args) -> None:
    import psycopg.errors

    from memory_vault.models.db import close_pool, init_pool
    from memory_vault.scheduler import schedules

    printable = schedules.printable
    await init_pool()
    try:
        try:
            await _run_schedule_command(args, schedules, printable)
        except psycopg.errors.UndefinedTable:
            # Migration 010 creates the table. Any other database error is not
            # caught here: it still surfaces as it did before.
            print("The schedules table does not exist yet. Run: memory-vault migrate")
            sys.exit(1)
    finally:
        await close_pool()


async def _run_schedule_command(args, schedules, printable) -> None:
    if args.schedule_cmd == "add":
        try:
            row = await schedules.add_schedule(args.name, args.cron, args.op, args.older_than)
        except schedules.ScheduleError as e:
            print(f"Schedule not added: {e}")
            sys.exit(1)
        print(f"Schedule added: {row['name']} (next run {str(row['next_run_at'])[:19]} UTC)")
    elif args.schedule_cmd == "remove":
        if await schedules.remove_schedule(args.name):
            print(f"Schedule removed: {args.name}")
        else:
            print(f"No schedule named: {args.name}")
            sys.exit(1)
    elif args.schedule_cmd == "list":
        rows = await schedules.list_schedules()
        if not rows:
            print("No schedules yet. Add one with: memory-vault schedule add --help")
            return
        print(
            f"{'NAME':<20} {'CRON (UTC)':<16} {'OPERATION':<16} {'AGE(d)':<7} "
            f"{'NEXT RUN':<20} {'ENABLED':<8} {'LAST':<8} LAST RESULT"
        )
        for r in rows:
            age = "-" if r["purge_age_days"] is None else printable(r["purge_age_days"])
            last = printable(r["last_status"] or "-")
            result = _format_schedule_result(r["last_result"])
            print(
                f"{printable(r['name']):<20} {printable(r['cron_expression']):<16} "
                f"{printable(r['operation']):<16} "
                f"{age:<7} {str(r['next_run_at'])[:19]:<20} "
                f"{'yes' if r['enabled'] else 'no':<8} {last:<8} {result}"
            )


async def _cmd_scheduler() -> int:
    from memory_vault.models.db import close_pool, init_pool
    from memory_vault.scheduler.loop import connection_options, run_scheduler

    # The statement timeout applies to this command's connections only.
    await init_pool(options=connection_options())
    try:
        return await run_scheduler()
    finally:
        await close_pool()


async def _cmd_status() -> None:
    from memory_vault.models.db import close_pool, fetch_all, fetch_one, health_check, init_pool
    from memory_vault.scheduler.schedules import printable

    await init_pool()

    health = await health_check()
    print(f"Database: {health['status']}")

    if health["status"] == "healthy":
        counts = await fetch_one(
            f"""SELECT count(*) FILTER (WHERE {_NOT_FORGOTTEN}) AS kept,
                       count(*) AS stored
                FROM chunks c"""  # nosec B608
        )
        spaces = await fetch_all(
            f"""SELECT ms.name, count(c.id) AS chunks
               FROM memory_spaces ms
               LEFT JOIN chunks c ON c.space_id = ms.id AND {_NOT_FORGOTTEN}
               GROUP BY ms.name ORDER BY ms.name"""  # nosec B608
        )

        print(f"Total chunks: {counts['kept']}")
        print(f"Forgotten chunks: {counts['stored'] - counts['kept']}")
        print("Spaces:")
        for s in spaces:
            print(f"  {printable(s['name'])}: {s['chunks']} chunks")

    await close_pool()


if __name__ == "__main__":
    main()

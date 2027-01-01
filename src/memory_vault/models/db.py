"""
Async database connection pool and query helpers for PostgreSQL + pgvector.

Uses psycopg 3 (async) with a connection pool. All queries go through
helper functions that handle cursor management and error logging.
"""

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout

from memory_vault.config import settings
from memory_vault.logging_config import error_words
from memory_vault.redaction import redact_secrets

logger = logging.getLogger(__name__)

# How long a pool keeps trying to replace one lost connection before it gives
# up on that attempt. The default is five minutes, with a wait that doubles
# after each failure, so a pool that lost its database can sit idle for tens of
# seconds after the database is back. A short limit ends an attempt early, and
# the next request that waits for a connection starts a new one at once.
RECONNECT_TIMEOUT_SECONDS = 5.0

# Length of each short wait the pool's helper makes while any client waits for
# a connection. Each one starts a new attempt when the pool has given up.
WAIT_SLICE_SECONDS = 1.0

# How long one connection attempt may take, for each address it tries. Without
# a limit of our own psycopg waits 130 seconds, longer than a request does.
CONNECT_TIMEOUT_SECONDS = 5
# How long closing waits for the pool's own tasks. A connection attempt that
# gets no answer would otherwise hold up the end of a command.
CLOSE_TIMEOUT_SECONDS = 1.0


def connect_limit() -> dict[str, int]:
    """The `connect_timeout` argument for a new connection, if ours applies.

    `PGCONNECT_TIMEOUT` keeps working: an argument would beat it, so none is
    passed when the variable holds a value.
    """
    if os.environ.get("PGCONNECT_TIMEOUT"):
        return {}
    return {"connect_timeout": CONNECT_TIMEOUT_SECONDS}


class DatabaseUnavailable(psycopg.OperationalError):
    """The database cannot be used at start.

    Its own text is general, because a running server can put it into an answer
    or a log. The settings and the server's words are separate fields, which
    only the command line prints.
    """

    def __init__(self, message: str, *, server_words: str, migration_login: bool = False):
        super().__init__(message)
        self.host = settings.db_host
        self.port = settings.db_port
        self.database = settings.db_name
        self.migration_login = migration_login
        self.user = settings.db_migration_user if migration_login else settings.db_user
        self.server_words = redact_secrets(server_words)


# The codes a server gives when it ends a connection or takes none.
_ENDED_BY_SERVER = ("57P01", "57P02", "57P03", "57P05")


def database_unreachable(error: BaseException) -> bool:
    """Whether `error` says that the connection to the database is gone.

    An error without a code comes from the client side: no connection was made,
    or it broke. Class 08 is the server's own class for connection errors.
    """
    if not isinstance(error, psycopg.OperationalError):
        return False
    code = error.sqlstate
    return code is None or code.startswith("08") or code in _ENDED_BY_SERVER


def _recording_connection_class(errors: list[Exception]) -> type[psycopg.AsyncConnection]:
    """A connection class that keeps the last failed attempt in `errors`.

    The pool only logs why an attempt failed, and then times out with a message
    that does not say. The pool's public `connection_class` lets us see it.
    """

    class _Recording(psycopg.AsyncConnection):
        @classmethod
        async def connect(cls, conninfo: str = "", **kwargs):
            try:
                return await super().connect(conninfo, **kwargs)
            except Exception as exc:
                errors[:] = [exc]
                raise

    return _Recording


class _CountingPool(AsyncConnectionPool):
    """A pool that knows how many of its connections are in use right now.

    Uses only the public `getconn` and `putconn`, which `connection()` calls.
    Pool statistics cannot tell a connection in use from one that is still
    being made, and the health check has to tell a busy pool from one that
    lost its database.
    """

    in_use = 0

    _waiting_clients = 0
    _nudger: asyncio.Task | None = None

    async def getconn(self, timeout: float | None = None):
        """Get a connection; while any client waits, keep new attempts coming.

        A pool gives up on replacing a lost connection after
        `RECONNECT_TIMEOUT_SECONDS` and then starts nothing by itself. Only a
        client that begins to wait starts a new attempt, so a client already
        waiting would wait for nothing. While at least one client waits, a
        helper task therefore begins a short wait of its own again and again
        (see `_nudge`). Real clients keep their single wait, so their order and
        their own timeout are the pool's, unchanged.
        """
        self._waiting_clients += 1
        if self._nudger is None or self._nudger.done():
            self._nudger = asyncio.create_task(self._nudge(), name="pool-reconnect-nudge")
        try:
            conn = await super().getconn(timeout)
        finally:
            self._waiting_clients -= 1
        self.in_use += 1
        return conn

    async def _nudge(self) -> None:
        """Wait for a connection in short slices while clients wait.

        It sleeps one slice first, so a request that gets its connection at
        once costs the pool nothing. After that, each new wait makes the pool
        start a connection attempt when it has none running. A client that
        arrives after the helper stands behind it in the queue, so a
        connection can pass through the helper; it hands it straight back.
        An unexpected error is logged and the loop goes on after a pause, so
        waiting clients are never left with nobody trying, and never with a
        busy loop.
        """
        await asyncio.sleep(WAIT_SLICE_SECONDS)
        while self._waiting_clients > 0:
            try:
                conn = await super().getconn(WAIT_SLICE_SECONDS)
                await super().putconn(conn)
            except PoolTimeout:
                continue
            except PoolClosed:
                return
            except Exception:
                logger.warning("pool reconnect helper failed, trying again", exc_info=True)
                await asyncio.sleep(WAIT_SLICE_SECONDS)

    async def close(self, *args, **kwargs) -> None:
        nudger, self._nudger = self._nudger, None
        if nudger is not None and not nudger.done():
            nudger.cancel()
            await asyncio.gather(nudger, return_exceptions=True)
        await super().close(*args, **kwargs)

    async def putconn(self, conn) -> None:
        self.in_use -= 1
        await super().putconn(conn)


_pool: AsyncConnectionPool | None = None

# Set when the pool could not be opened because the database can't be used.
# `memory-vault api` reads it: uvicorn does not pass the error on.
start_failure: DatabaseUnavailable | None = None

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


async def init_pool(
    min_size: int = 2,
    max_size: int = 10,
    conninfo: str | None = None,
    options: str | None = None,
) -> AsyncConnectionPool:
    """Create and open the async connection pool.

    ``conninfo`` overrides the runtime credentials; the migration path passes
    ``settings.migration_database_url`` so DDL runs as a role the serving pool
    does not use. Everything else leaves it unset.

    ``options`` is a libpq ``options`` string (for example
    ``-c statement_timeout=600000``) applied to every connection in the pool. It
    is passed as a keyword argument, never pasted into the conninfo. Only the
    scheduler sets it; the API, MCP and other commands keep the server default.

    On any failure during construction, ``open()``, or the post-open
    dimension check, the partially-initialized pool is closed on a
    best-effort basis and ``_pool`` is cleared before re-raising. This
    keeps the in-process retry path clean: a later ``init_pool()`` call
    constructs and opens a fresh pool rather than returning the failed
    one from the module-level cache.
    """
    global _pool, start_failure
    if _pool is not None:
        return _pool
    start_failure = None

    connect_errors: list[Exception] = []
    pool = _CountingPool(
        conninfo=conninfo or settings.database_url,
        connection_class=_recording_connection_class(connect_errors),
        reconnect_timeout=RECONNECT_TIMEOUT_SECONDS,
        min_size=min_size,
        max_size=max_size,
        open=False,
        # Validate liveness on checkout. Without this a connection that died
        # while idle — common when the DB is across a network link — is handed
        # out and the first query on it fails.
        check=AsyncConnectionPool.check_connection,
        kwargs={
            "row_factory": dict_row,
            "autocommit": False,
            **connect_limit(),
            **({"options": options} if options else {}),
        },
    )
    try:
        await pool.open()
        _pool = pool
        logger.info("Connection pool opened (min=%d, max=%d)", min_size, max_size)
        await _verify_embedding_dimension()
    except Exception as exc:
        # Best-effort teardown of any resources the pool acquired before failing;
        # then clear the module cache so the next init_pool() call retries cleanly.
        try:
            await pool.close()
        except Exception as close_error:
            logger.error(
                "failed to close pool after init failure: %s",
                error_words(close_error),
                exc_info=close_error if logger.isEnabledFor(logging.DEBUG) else None,
            )
        _pool = None
        if not isinstance(exc, PoolTimeout):
            raise
        start_failure = DatabaseUnavailable(
            str(exc),
            server_words=str(connect_errors[0])
            if connect_errors
            else "no answer from the database server",
            migration_login=bool(settings.db_migration_user)
            and conninfo == settings.migration_database_url,
        )
        # `from None`: no traceback of ours may show the driver's error.
        raise start_failure from None

    return _pool


async def _verify_embedding_dimension() -> None:
    """Fail fast if EMBEDDING_DIMENSIONS does not match the schema.

    The `chunks.embedding` column type is `vector(N)`; N is fixed at CREATE
    TABLE. If `settings.embedding_dimensions` diverges, every INSERT/SELECT of
    an embedding blows up mid-request. Cheaper for the process to refuse to
    start than to accept traffic and error on the first embedding.

    Skips silently before migration 001 has ever run (fresh install) — the
    check has nothing to compare against yet, and run_migrations() is the
    next natural step in that flow.
    """
    schema_dim = await fetch_one(
        """SELECT a.atttypmod AS dim
           FROM pg_attribute a
           JOIN pg_class c ON c.oid = a.attrelid
           WHERE c.relname = 'chunks' AND a.attname = 'embedding'"""
    )
    if schema_dim is None:
        return  # Pre-migration; nothing to verify yet.

    configured = settings.embedding_dimensions
    actual = int(schema_dim["dim"])
    if configured != actual:
        raise RuntimeError(
            f"EMBEDDING_DIMENSIONS={configured} does not match the "
            f"chunks.embedding vector({actual}) column in the connected "
            f"database. Set EMBEDDING_DIMENSIONS={actual} or point at a "
            f"database whose schema matches your configured dimension."
        )


async def get_pool() -> AsyncConnectionPool:
    """Return the active pool, initializing if needed."""
    if _pool is None:
        await init_pool()
    return _pool  # type: ignore[return-value]


async def close_pool() -> None:
    """Gracefully close the connection pool."""
    global _pool
    if _pool is not None:
        await _pool.close(timeout=CLOSE_TIMEOUT_SECONDS)
        _pool = None
        logger.info("Connection pool closed")


def _log_statement_failure(helper: str, sql: str, exc: Exception) -> None:
    """Log a failed statement without the text of the error.

    Postgres error text can quote the values the statement held (a unique
    violation names the duplicate key), and these helpers serve every caller.
    So the default is the SQL template and the exception's class. The traceback,
    which carries the raw message, is attached only when DEBUG logging is on.
    """
    logger.error(
        "%s failed (%s) — SQL: %s",
        helper,
        type(exc).__name__,
        sql,
        exc_info=exc if logger.isEnabledFor(logging.DEBUG) else None,
    )


async def execute_query(
    sql: str,
    params: tuple | dict | None = None,
    *,
    commit: bool = True,
) -> int:
    """Execute a DML statement. Returns rows affected."""
    pool = await get_pool()
    async with pool.connection() as conn:
        try:
            cur = await conn.execute(sql, params)
            rowcount = cur.rowcount
            if commit:
                await conn.commit()
            return rowcount
        except Exception as exc:
            await conn.rollback()
            _log_statement_failure("execute_query", sql, exc)
            raise


async def fetch_one(
    sql: str,
    params: tuple | dict | None = None,
) -> dict[str, Any] | None:
    """Fetch a single row as a dict (or None)."""
    pool = await get_pool()
    async with pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchone()  # type: ignore[return-value]


async def execute_returning(
    sql: str,
    params: tuple | dict | None = None,
) -> dict[str, Any] | None:
    """Execute a DML statement with RETURNING and commit. Returns the row, or None.

    `fetch_one` leaves the commit to psycopg's context manager, which is fine
    for reads but leaves a write's durability resting on an implicit detail.
    This helper commits explicitly and rolls back on error, matching
    `execute_query`, while still handing back the RETURNING row that
    distinguishes an insert from an `ON CONFLICT DO NOTHING` no-op.
    """
    pool = await get_pool()
    async with pool.connection() as conn:
        try:
            cur = await conn.execute(sql, params)
            row = await cur.fetchone()
            await conn.commit()
            return row  # type: ignore[return-value]
        except Exception as exc:
            await conn.rollback()
            _log_statement_failure("execute_returning", sql, exc)
            raise


async def fetch_all(
    sql: str,
    params: tuple | dict | None = None,
    *,
    timeout: float | None = None,
) -> list[dict[str, Any]]:
    """Fetch all rows as a list of dicts.

    `timeout` is how long to wait for a connection; None is the pool's own limit.
    """
    pool = await get_pool()
    async with pool.connection(timeout=timeout) as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall()  # type: ignore[return-value]


# How long the health check waits, in two steps, so that it answers within five
# seconds. First for a connection from the pool, as a normal request would get
# one. When none comes in that time, the pool is either really busy (every
# connection checked out) or it cannot give a connection (the database is down,
# or the pool has not reconnected yet). Only the first is "ok".
HEALTH_POOL_WAIT_SECONDS = 3.0
HEALTH_PROBE_SECONDS = 1.5


async def _probe_database(pool: AsyncConnectionPool) -> None:
    """Connect to the database directly, outside the pool, and run one query.

    Raises when the database does not answer in `HEALTH_PROBE_SECONDS`.
    """

    async def _connect_and_ask() -> None:
        conn = await psycopg.AsyncConnection.connect(
            pool.conninfo,
            connect_timeout=max(1, int(HEALTH_PROBE_SECONDS)),
            autocommit=True,
        )
        try:
            await conn.execute("SELECT 1")
        finally:
            await conn.close()

    await asyncio.wait_for(_connect_and_ask(), timeout=HEALTH_PROBE_SECONDS)


async def health_check() -> dict[str, Any]:
    """Run a lightweight check and return pool + server status.

    "Healthy" means a normal request sent now would get a connection: at once,
    or after waiting its turn because every connection is really in use (then
    `busy` is set, and a direct connection confirms the database answers).
    A pool that has no connection to give while some of its connections are not
    in use is still reconnecting, or its database is down: "unhealthy".
    """
    pool = await get_pool()
    try:
        async with pool.connection(timeout=HEALTH_POOL_WAIT_SECONDS) as conn:
            row = await conn.execute("SELECT version(), now() AS server_time")
            result = await row.fetchone()
            return {
                "status": "healthy",
                "server_version": result["version"],  # type: ignore[index]
                "server_time": str(result["server_time"]),  # type: ignore[index]
                "pool_size": pool.get_stats()["pool_size"],
            }
    except PoolTimeout as e:
        in_use = getattr(pool, "in_use", 0)
        if in_use < pool.max_size:
            logger.error(
                "Health check failed: %s (%d of %d connections in use)",
                error_words(e),
                in_use,
                pool.max_size,
            )
            return {"status": "unhealthy", "error": str(e)}
        try:
            await _probe_database(pool)
        except Exception as probe_error:
            logger.error(
                "Health check failed: %s; direct connection: %s",
                error_words(e),
                error_words(probe_error),
            )
            return {"status": "unhealthy", "error": str(probe_error) or str(e)}
        logger.info("Health check: no free pool connection, but the database answers (busy)")
        return {"status": "healthy", "busy": True, "pool_size": pool.get_stats()["pool_size"]}
    except Exception as e:
        logger.error("Health check failed: %s", error_words(e))
        return {"status": "unhealthy", "error": str(e)}


# One migration at a time. The key of the advisory lock is its own, not the
# scheduler's, and it never changes between versions: a start of another
# version must find the same lock.
MIGRATION_LOCK_KEY = 0x4D564D4947  # "MVMIG"

# How long a start waits for another one while no further file gets recorded,
# how long it pauses between two tries, and how often it says that it waits.
MIGRATION_WAIT_SECONDS = 300
MIGRATION_RETRY_SECONDS = 1.0
MIGRATION_NOTICE_SECONDS = 30.0


class MigrationLockTimeout(Exception):
    """Another migration held the lock and recorded no further file for too long."""

    def __init__(self, pid: int | None, seconds: float):
        super().__init__(f"the migration lock was not free for {seconds} seconds")
        self.pid = pid
        self.seconds = seconds


# Every statement of the migration path is run with `prepare=False`: psycopg
# prepares a statement after five uses, the waiting loop gets there in seconds,
# and a prepared statement can fail behind a connection pooler.


async def _applied_migrations(conn) -> set[str]:
    """The recorded file names. No table yet means that nothing is recorded."""
    cur = await conn.execute(
        "SELECT to_regclass('_migrations') IS NOT NULL AS there", prepare=False
    )
    if not (await cur.fetchone())["there"]:
        return set()
    cur = await conn.execute("SELECT filename FROM _migrations", prepare=False)
    return {row["filename"] for row in await cur.fetchall()}


async def _migration_lock_holder(conn) -> int | None:
    """The Postgres process that holds the migration lock in this database, if any."""
    cur = await conn.execute(
        """SELECT pid FROM pg_locks
           WHERE locktype = 'advisory' AND granted AND objsubid = 1
             AND classid = %s AND objid = %s
             AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
           LIMIT 1""",
        (MIGRATION_LOCK_KEY >> 32, MIGRATION_LOCK_KEY & 0xFFFFFFFF),
        prepare=False,
    )
    row = await cur.fetchone()
    return None if row is None else row["pid"]


async def _apply_migration(conn, migration: Path) -> None:
    """Run one file and record it, in the transaction that holds the lock."""
    logger.info("Applying migration: %s", migration.name)
    await conn.execute(migration.read_text(), prepare=False)
    if conn.info.transaction_status != psycopg.pq.TransactionStatus.INTRANS:
        raise RuntimeError(
            f"Migration {migration.name} ended its transaction, which also frees the "
            "migration lock. It is not recorded."
        )
    await conn.execute(
        "INSERT INTO _migrations (filename) VALUES (%s)", (migration.name,), prepare=False
    )
    await conn.commit()
    logger.info("Migration applied: %s", migration.name)


async def run_migrations() -> None:
    """Run all SQL migration files in order. Tracks applied migrations.

    Safe to run from several processes at once. One turn is one transaction:
    take the advisory lock, read the applied list again, apply the first file
    that is missing, record it, commit. The end of the transaction frees the
    lock, also after an error or when the process dies, and it works behind a
    pooler in transaction mode. A start that finds nothing to do takes no lock.

    Raises `MigrationLockTimeout` when the lock stays taken and no further file
    gets recorded for `MIGRATION_WAIT_SECONDS`.

    Rule for migration files, because each one runs inside that transaction:

    - no BEGIN, COMMIT, ROLLBACK, END or ABORT as a statement, and no
      START TRANSACTION or PREPARE TRANSACTION (a COMMIT would free the lock halfway);
    - no CREATE INDEX CONCURRENTLY and no VACUUM;
    - no session advisory lock, and SET LOCAL instead of SET.
    """
    pool = await get_pool()
    files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    names = {f.name for f in files}

    async with pool.connection() as conn:
        applied = await _applied_migrations(conn)
        await conn.rollback()
        if names <= applied:
            return

        recorded = len(names & applied)
        progress_at = time.monotonic()
        notice_at: float | None = None

        while True:
            # A stricter server default would read the applied list as it was
            # before the lock was ours.
            await conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED", prepare=False)
            cur = await conn.execute(
                "SELECT pg_try_advisory_xact_lock(%s) AS taken",
                (MIGRATION_LOCK_KEY,),
                prepare=False,
            )
            if (await cur.fetchone())["taken"]:
                await conn.execute(
                    """CREATE TABLE IF NOT EXISTS _migrations (
                           filename TEXT PRIMARY KEY,
                           applied_at TIMESTAMPTZ DEFAULT now()
                       )""",
                    prepare=False,
                )
                applied = await _applied_migrations(conn)
                pending = [f for f in files if f.name not in applied]
                if not pending:
                    await conn.commit()
                    return
                await _apply_migration(conn, pending[0])
                recorded = len(names & applied) + 1
                progress_at = time.monotonic()
                notice_at = None
                continue

            # Another start has the lock. Only files that this version ships
            # count as its progress.
            count = len(names & await _applied_migrations(conn))
            now = time.monotonic()
            if count > recorded:
                recorded, progress_at = count, now
            give_up = now - progress_at >= MIGRATION_WAIT_SECONDS
            say = notice_at is None or now >= notice_at
            pid = await _migration_lock_holder(conn) if give_up or say else None
            await conn.rollback()

            if give_up:
                raise MigrationLockTimeout(pid, MIGRATION_WAIT_SECONDS)
            if say:
                who = f" (database process {pid})" if pid is not None else ""
                print(
                    f"Another migration is running{who}. "
                    f"Waiting up to {MIGRATION_WAIT_SECONDS} seconds for it.",
                    flush=True,
                )
                notice_at = (now if notice_at is None else notice_at) + MIGRATION_NOTICE_SECONDS
            await asyncio.sleep(MIGRATION_RETRY_SECONDS)

"""
Async database connection pool and query helpers for PostgreSQL + pgvector.

Uses psycopg 3 (async) with a connection pool. All queries go through
helper functions that handle cursor management and error logging.
"""

import asyncio
import logging
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout

from memory_vault.config import settings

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
    global _pool
    if _pool is not None:
        return _pool

    pool = _CountingPool(
        conninfo=conninfo or settings.database_url,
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
            **({"options": options} if options else {}),
        },
    )
    try:
        await pool.open()
        _pool = pool
        logger.info("Connection pool opened (min=%d, max=%d)", min_size, max_size)
        await _verify_embedding_dimension()
    except Exception:
        # Best-effort teardown of any resources the pool acquired before failing;
        # then clear the module cache so the next init_pool() call retries cleanly.
        try:
            await pool.close()
        except Exception:
            logger.exception("failed to close pool after init failure")
        _pool = None
        raise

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
        await _pool.close()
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
) -> list[dict[str, Any]]:
    """Fetch all rows as a list of dicts."""
    pool = await get_pool()
    async with pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall()  # type: ignore[return-value]


async def fetch_all_with_setting(
    setting: str,
    value: str,
    sql: str,
    params: tuple | dict | None = None,
) -> list[dict[str, Any]]:
    """Run `sql` with a Postgres setting applied for that statement only.

    The setting has to be applied on the same connection that runs the query,
    which `fetch_all` cannot do — it takes a connection from the pool, runs one
    statement and hands it back, so a separate `SET LOCAL` call would land on a
    different connection and be silently lost.

    `set_config(..., is_local => true)` scopes the value to the surrounding
    transaction, so it is discarded when this connection returns to the pool
    rather than leaking into whatever query borrows it next. Verified: a
    following pooled call reads the server default again.

    `set_config` is used rather than `SET LOCAL` because the value goes through
    as a bound parameter. `SET LOCAL` only accepts a literal, which would mean
    interpolating a caller-supplied value into SQL.
    """
    pool = await get_pool()
    async with pool.connection() as conn:
        await conn.execute("SELECT set_config(%s, %s, true)", (setting, value))
        cur = await conn.execute(sql, params)
        return await cur.fetchall()  # type: ignore[return-value]


async def has_column(table: str, column: str) -> bool:
    """
    Whether `column` exists on `table` in the connected database.

    Used to detect whether a not-yet-applied migration's columns are available, so
    callers can degrade gracefully (an interim compatibility proxy, or a clear
    "unavailable until migration" message) instead of erroring or half-writing
    against a database that's behind the code. No caching: called rarely (once per
    recall/mutation call, not in a hot loop), and a schema change applied while the
    server is running should be picked up on the very next call, not require a
    restart to notice.
    """
    row = await fetch_one(
        """SELECT 1 FROM information_schema.columns
           WHERE table_name = %s AND column_name = %s""",
        (table, column),
    )
    return row is not None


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
                "Health check failed: %s (%d of %d connections in use)", e, in_use, pool.max_size
            )
            return {"status": "unhealthy", "error": str(e)}
        try:
            await _probe_database(pool)
        except Exception as probe_error:
            logger.error("Health check failed: %s; direct connection: %s", e, probe_error)
            return {"status": "unhealthy", "error": str(probe_error) or str(e)}
        logger.info("Health check: no free pool connection, but the database answers (busy)")
        return {"status": "healthy", "busy": True, "pool_size": pool.get_stats()["pool_size"]}
    except Exception as e:
        logger.error("Health check failed: %s", e)
        return {"status": "unhealthy", "error": str(e)}


async def run_migrations() -> None:
    """Run all SQL migration files in order. Tracks applied migrations."""
    pool = await get_pool()
    async with pool.connection() as conn:
        # Create tracking table if it doesn't exist
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS _migrations (
                filename TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ DEFAULT now()
            )
        """)
        await conn.commit()

        # Get already-applied migrations
        cur = await conn.execute("SELECT filename FROM _migrations ORDER BY filename")
        applied = {row["filename"] for row in await cur.fetchall()}

        # Run pending migrations in order
        migration_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
        for migration in migration_files:
            if migration.name in applied:
                continue

            logger.info("Applying migration: %s", migration.name)
            sql = migration.read_text()
            await conn.execute(sql)
            await conn.execute(
                "INSERT INTO _migrations (filename) VALUES (%s)",
                (migration.name,),
            )
            await conn.commit()
            logger.info("Migration applied: %s", migration.name)

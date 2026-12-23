"""Shared Postgres sliding-window budgets (rate limits used by all workers)."""

import logging
import random
from typing import Any

from psycopg_pool import AsyncConnectionPool

logger = logging.getLogger(__name__)

# Registry of budget tables and their key columns. Budget SQL is built only
# from these literals (keys stay query parameters), so callers can never
# inject identifiers.
_BUDGET_TABLES = {
    "tinyfish_rate_hits": "resource",
    "chat_rate_hits": "client_ip",
}

TINYFISH_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS tinyfish_rate_hits (
        resource TEXT NOT NULL,
        hit_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_tinyfish_rate_hits_resource_time
        ON tinyfish_rate_hits (resource, hit_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_tinyfish_rate_hits_time
        ON tinyfish_rate_hits (hit_at)
    """,
)

CHAT_RATE_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS chat_rate_hits (
        client_ip TEXT NOT NULL,
        hit_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_chat_rate_hits_ip_time
        ON chat_rate_hits (client_ip, hit_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_chat_rate_hits_time
        ON chat_rate_hits (hit_at)
    """,
)


async def ensure_tinyfish_schema(pool: AsyncConnectionPool) -> None:
    """Create the centralized web-budget table and indexes if absent."""
    async with pool.connection() as conn, conn.transaction():
        for statement in TINYFISH_SCHEMA_STATEMENTS:
            await conn.execute(statement)


async def ensure_chat_rate_schema(pool: AsyncConnectionPool) -> None:
    """Create the global rate-budget table and indexes if absent."""
    async with pool.connection() as conn, conn.transaction():
        for statement in CHAT_RATE_SCHEMA_STATEMENTS:
            await conn.execute(statement)


class SlidingWindowBudget:
    """Sliding-window budget counting hits in Postgres across all workers.

    Acquires serialize on a transaction-scoped advisory lock per key, so
    concurrent workers cannot both slip under the limit together. The lock is
    transaction-scoped and therefore safe on transaction-mode poolers.
    """

    def __init__(
        self,
        pool: Any,
        *,
        table: str,
        key: str,
        limit: int,
        window_seconds: float = 60.0,
        global_prune_probability: float = 0.01,
    ) -> None:
        if table not in _BUDGET_TABLES:
            raise ValueError(f"Unknown budget table: {table!r}")
        self._pool = pool
        self._table = table
        self._key_column = _BUDGET_TABLES[table]
        self._key = key
        self._limit = limit
        self._window_seconds = window_seconds
        self._global_prune_probability = global_prune_probability

    @property
    def limit(self) -> int:
        """Return the max units allowed per window."""
        return self._limit

    async def acquire(self, units: int = 1) -> float | None:
        """Take budget units; return None, else seconds until budget frees up."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (self._key,))
            await cur.execute(
                f"DELETE FROM {self._table} "
                f"WHERE {self._key_column} = %s AND hit_at <= NOW() - (%s * INTERVAL '1 second')",
                (self._key, self._window_seconds),
            )
            await cur.execute(
                f"SELECT COUNT(*) FROM {self._table} WHERE {self._key_column} = %s",
                (self._key,),
            )
            row = await cur.fetchone()
            used = int(row[0]) if row else 0
            if used + units <= self._limit:
                await cur.execute(
                    f"INSERT INTO {self._table} ({self._key_column}) "
                    "SELECT %s FROM generate_series(1, %s)",
                    (self._key, units),
                )
                wait: float | None = None
            else:
                await cur.execute(
                    "SELECT EXTRACT(EPOCH FROM ("
                    "MIN(hit_at) + (%s * INTERVAL '1 second') - NOW())) "
                    f"FROM {self._table} WHERE {self._key_column} = %s",
                    (self._window_seconds, self._key),
                )
                wait_row = await cur.fetchone()
                wait_value = wait_row[0] if wait_row and wait_row[0] is not None else 0.0
                wait = max(0.0, float(wait_value))
        await self._maybe_prune_globally()
        return wait

    async def remaining(self) -> int:
        """Return unused budget units in the current window."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT COUNT(*) FROM {self._table} "
                f"WHERE {self._key_column} = %s AND hit_at > NOW() - (%s * INTERVAL '1 second')",
                (self._key, self._window_seconds),
            )
            row = await cur.fetchone()
            used = int(row[0]) if row else 0
            return max(0, self._limit - used)

    async def _maybe_prune_globally(self) -> None:
        """Occasionally delete expired rows for keys that never return.

        Per-key pruning leaves one row behind for every key seen once (a new
        visitor, a rotated header value). The sample rate scales the cleanup
        with traffic: the busier the table, the more often it is swept.
        Best-effort in its own transaction; a failure only delays cleanup.
        """
        if random.random() >= self._global_prune_probability:
            return
        try:
            async with self._pool.connection() as conn, conn.transaction():
                await conn.execute(
                    f"DELETE FROM {self._table} WHERE hit_at <= NOW() - (%s * INTERVAL '1 second')",
                    (self._window_seconds,),
                )
        except Exception:
            logger.warning(
                "Global budget prune failed for %s; will retry on a later check",
                self._table,
                exc_info=True,
            )

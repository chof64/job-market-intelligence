"""Per-IP rate limiting for chat endpoints (global sliding window).

Budgets live in Postgres so every server worker counts against one shared
pool; without a database the middleware falls back to a per-process limiter.
"""

import logging
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

PUBLIC_RATE_LIMITED = "Too many chat requests. Please wait a moment and try again."

# Paths covered by the limiter. Health/root stay unlimited so load balancers
# and uptime probes never trip over chat abuse protection.
LIMITED_PATH_PREFIX = "/chat"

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
)


async def ensure_chat_rate_schema(pool: Any) -> None:
    """Create the global rate-budget table and index if absent."""
    async with pool.connection() as conn, conn.transaction():
        for statement in CHAT_RATE_SCHEMA_STATEMENTS:
            await conn.execute(statement)


class SlidingWindowLimiter:
    """Sliding-window limiter: at most `per_minute` hits per key per 60 seconds."""

    def __init__(
        self,
        per_minute: int,
        *,
        max_clients: int = 10000,
        now_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._per_minute = per_minute
        self._max_clients = max_clients
        self._now_fn = now_fn
        self._hits: dict[str, deque[float]] = {}

    def check(self, key: str) -> float | None:
        """Record one hit; return None, else seconds until budget frees up."""
        now = self._now_fn()
        hits = self._hits.get(key)
        if hits is None:
            if len(self._hits) >= self._max_clients:
                # Bound memory under IP rotation: evict the oldest-tracked client.
                self._hits.pop(next(iter(self._hits)))
            hits = deque()
            self._hits[key] = hits
        cutoff = now - 60.0
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= self._per_minute:
            return max(0.0, hits[0] + 60.0 - now)
        hits.append(now)
        return None


class DbSlidingWindowLimiter:
    """Sliding-window limiter counting hits in Postgres across all workers.

    Acquires serialize on a transaction-scoped advisory lock per key, so
    concurrent workers cannot both slip under the limit together. The lock is
    transaction-scoped and therefore safe on transaction-mode poolers.
    """

    def __init__(self, pool: Any, per_minute: int, window_seconds: float = 60.0) -> None:
        self._pool = pool
        self._per_minute = per_minute
        self._window_seconds = window_seconds

    async def check(self, key: str) -> float | None:
        """Record one hit; return None, else seconds until budget frees up."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
            await cur.execute(
                "DELETE FROM chat_rate_hits "
                "WHERE client_ip = %s AND hit_at <= NOW() - (%s * INTERVAL '1 second')",
                (key, self._window_seconds),
            )
            await cur.execute(
                "SELECT COUNT(*) FROM chat_rate_hits WHERE client_ip = %s",
                (key,),
            )
            row = await cur.fetchone()
            used = int(row[0]) if row else 0
            if used + 1 <= self._per_minute:
                await cur.execute(
                    "INSERT INTO chat_rate_hits (client_ip) VALUES (%s)",
                    (key,),
                )
                return None
            await cur.execute(
                "SELECT EXTRACT(EPOCH FROM ("
                "MIN(hit_at) + (%s * INTERVAL '1 second') - NOW())) "
                "FROM chat_rate_hits WHERE client_ip = %s",
                (self._window_seconds, key),
            )
            wait_row = await cur.fetchone()
            wait = float(wait_row[0]) if wait_row and wait_row[0] is not None else 0.0
            return max(0.0, wait)


def _request_pool(scope: Scope) -> Any | None:
    """Return the Postgres pool from app state, or None when unavailable."""
    app = scope.get("app")
    db = getattr(app.state, "db", None) if app is not None else None
    return getattr(db, "pool", None) if db is not None else None


def _client_ip(scope: Scope, *, trust_proxy_headers: bool) -> str:
    """Return the request's IP, honoring X-Forwarded-For only when configured."""
    if trust_proxy_headers:
        for name, value in scope.get("headers", []):
            if name.lower() == b"x-forwarded-for":
                first = value.decode("latin-1").split(",", 1)[0].strip()
                if first:
                    return first
    client = scope.get("client")
    if client is not None:
        return str(client[0])
    return "unknown"


class ChatRateLimitMiddleware:
    """Pure-ASGI middleware rejecting over-budget chat requests with 429.

    Only inspects the scope and passes conforming requests through untouched,
    so SSE streams flow exactly as before. Counts against the shared Postgres
    budget whenever a database is configured; otherwise (or when the budget
    check itself fails) falls back to a per-process limiter so a database
    blip never takes chat down with it.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        per_minute: int,
        trust_proxy_headers: bool = False,
    ) -> None:
        self.app = app
        self._per_minute = per_minute
        self._fallback = SlidingWindowLimiter(per_minute)
        self._trust_proxy_headers = trust_proxy_headers

    async def _check_budget(self, scope: Scope) -> float | None:
        """Return None when the request fits the budget, else retry-after seconds."""
        key = _client_ip(scope, trust_proxy_headers=self._trust_proxy_headers)
        pool = _request_pool(scope)
        if pool is not None:
            try:
                return await DbSlidingWindowLimiter(pool, self._per_minute).check(key)
            except Exception:
                logger.warning(
                    "Chat budget check failed; falling back to process-local limit",
                    exc_info=True,
                )
        return self._fallback.check(key)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(LIMITED_PATH_PREFIX):
            await self.app(scope, receive, send)
            return
        retry_after = await self._check_budget(scope)
        if retry_after is not None:
            response = JSONResponse(
                {"detail": PUBLIC_RATE_LIMITED},
                status_code=429,
                headers={"Retry-After": str(int(retry_after) + 1)},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

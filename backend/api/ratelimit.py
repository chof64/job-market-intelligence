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

from db.budgets import SlidingWindowBudget

logger = logging.getLogger(__name__)

PUBLIC_RATE_LIMITED = "Too many chat requests. Please wait a moment and try again."

# Paths covered by the limiter. Health/root stay unlimited so load balancers
# and uptime probes never trip over chat abuse protection.
LIMITED_PATH_PREFIX = "/chat"

CHAT_RATE_BUDGET_TABLE = "chat_rate_hits"

# Minimum seconds between fallback warnings so a database outage logs once a
# minute instead of once per request.
FALLBACK_WARN_INTERVAL_SECONDS = 60.0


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
    budget whenever a database is configured, mirroring allowed hits locally
    so the fallback continues the same budget; otherwise (or when the budget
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
        self._last_fallback_warn = 0.0

    async def _check_budget(self, scope: Scope) -> float | None:
        """Return None when the request fits the budget, else retry-after seconds."""
        key = _client_ip(scope, trust_proxy_headers=self._trust_proxy_headers)
        pool = _request_pool(scope)
        if pool is not None:
            try:
                budget = SlidingWindowBudget(
                    pool, table=CHAT_RATE_BUDGET_TABLE, key=key, limit=self._per_minute
                )
                wait = await budget.acquire()
            except Exception:
                if self._should_warn_fallback():
                    logger.warning(
                        "Chat budget check failed; falling back to process-local limit",
                        exc_info=True,
                    )
            else:
                if wait is None:
                    # Mirror allowed hits locally so the fallback continues the
                    # same budget (instead of granting a fresh one) when the
                    # database next blips. Denied hits record nothing anywhere.
                    self._fallback.check(key)
                return wait
        return self._fallback.check(key)

    def _should_warn_fallback(self) -> bool:
        """Return True at most once a minute so outages don't spam the log."""
        now = time.monotonic()
        if now - self._last_fallback_warn < FALLBACK_WARN_INTERVAL_SECONDS:
            return False
        self._last_fallback_warn = now
        return True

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

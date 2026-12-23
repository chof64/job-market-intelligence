"""Per-IP rate limiting for chat endpoints (in-process sliding window)."""

import time
from collections import deque
from collections.abc import Callable

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

PUBLIC_RATE_LIMITED = "Too many chat requests. Please wait a moment and try again."

# Paths covered by the limiter. Health/root stay unlimited so load balancers
# and uptime probes never trip over chat abuse protection.
LIMITED_PATH_PREFIX = "/chat"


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
    so SSE streams flow exactly as before. Each server worker enforces its own
    budget; divide the per-minute setting by worker count when scaling out.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        per_minute: int,
        trust_proxy_headers: bool = False,
    ) -> None:
        self.app = app
        self._limiter = SlidingWindowLimiter(per_minute)
        self._trust_proxy_headers = trust_proxy_headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(LIMITED_PATH_PREFIX):
            await self.app(scope, receive, send)
            return
        retry_after = self._limiter.check(
            _client_ip(scope, trust_proxy_headers=self._trust_proxy_headers)
        )
        if retry_after is not None:
            response = JSONResponse(
                {"detail": PUBLIC_RATE_LIMITED},
                status_code=429,
                headers={"Retry-After": str(int(retry_after) + 1)},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

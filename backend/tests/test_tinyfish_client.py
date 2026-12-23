"""Tests for the TinyFish search/fetch HTTP client (mocked transport)."""

import asyncio
import os
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
from pytest import MonkeyPatch

from api.config import Settings
from providers.tinyfish import (
    TINYFISH_SCHEMA_STATEMENTS,
    DbRateLimiter,
    RateLimiter,
    TinyFishClient,
    TinyFishError,
    build_tinyfish_client,
    ensure_tinyfish_schema,
    fetch_rate_limiter,
    search_rate_limiter,
)

SEARCH_BODY = {
    "query": "backend engineer Berlin",
    "results": [
        {
            "position": 1,
            "site_name": "example.com",
            "title": "Backend Engineer Jobs",
            "snippet": "Many openings...",
            "url": "https://example.com/jobs",
        }
    ],
    "total_results": 1,
    "page": 0,
}

FETCH_BODY = {
    "results": [
        {
            "url": "https://example.com/jobs",
            "final_url": "https://example.com/jobs",
            "title": "Jobs",
            "language": "en",
            "format": "markdown",
            "text": "# Jobs\n\nApply now.",
        }
    ],
    "errors": [{"url": "https://example.com/wall", "error": "login_required"}],
}


def _client(handler, **kwargs) -> TinyFishClient:
    """Build a client whose HTTP layer is driven by a mock handler."""
    transport = httpx2.MockTransport(handler)
    http_client = httpx2.AsyncClient(transport=transport)
    kwargs.setdefault("search_limiter", RateLimiter(limit=1000))
    kwargs.setdefault("fetch_limiter", RateLimiter(limit=10000))
    return TinyFishClient(api_key="[REDACTED]", http_client=http_client, **kwargs)


@pytest.fixture(autouse=True)
def _reset_shared_budgets() -> None:
    """Reset the process-wide limiters before each test."""
    search_rate_limiter.reset()
    fetch_rate_limiter.reset()
    search_rate_limiter.limit = 30
    fetch_rate_limiter.limit = 150


class FakeCursor:
    """Minimal async cursor recording statements with scripted reads."""

    def __init__(self, fetchone_results: list[Any] | None = None) -> None:
        self.executed: list[tuple[str, Any]] = []
        self._fetchone_results = list(fetchone_results or [])

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))

    async def fetchone(self) -> Any:
        if self._fetchone_results:
            return self._fetchone_results.pop(0)
        return None


class FakeConnection:
    """Minimal async connection exposing transaction() and cursor()."""

    def __init__(self, cursor: FakeCursor) -> None:
        self.cursor_obj = cursor

    async def execute(self, sql: str, params: Any = None) -> None:
        await self.cursor_obj.execute(sql, params)

    @asynccontextmanager
    async def transaction(self):  # type: ignore[no-untyped-def]
        yield

    @asynccontextmanager
    async def cursor(self):  # type: ignore[no-untyped-def]
        yield self.cursor_obj


class FakePool:
    """Minimal async pool yielding a FakeConnection."""

    def __init__(self, fetchone_results: list[Any] | None = None) -> None:
        self.cursor = FakeCursor(fetchone_results=fetchone_results)
        self.conn = FakeConnection(self.cursor)

    @asynccontextmanager
    async def connection(self):  # type: ignore[no-untyped-def]
        yield self.conn


def test_search_sends_get_with_key_header_and_params() -> None:
    seen: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["method"] = request.method
        seen["headers"] = dict(request.headers)
        seen["params"] = dict(request.url.params)
        return httpx2.Response(200, json=SEARCH_BODY)

    data = asyncio.run(
        _client(handler).search(
            "backend engineer Berlin",
            purpose="research",
            location="DE",
            language="en",
            recency_minutes=10080,
        )
    )

    assert data == SEARCH_BODY
    assert seen["method"] == "GET"
    assert seen["headers"]["x-api-key"] == "[REDACTED]"
    assert seen["params"]["query"] == "backend engineer Berlin"
    assert seen["params"]["purpose"] == "research"
    assert seen["params"]["location"] == "DE"
    assert seen["params"]["language"] == "en"
    assert seen["params"]["recency_minutes"] == "10080"
    assert seen["params"]["domain_type"] == "web"
    assert "X-API-Key" not in str(seen["params"])


def test_search_rejects_empty_query_without_http_call() -> None:
    calls: list = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(200, json=SEARCH_BODY)

    with pytest.raises(TinyFishError, match="must not be empty"):
        asyncio.run(_client(handler).search("   "))
    assert calls == []


def test_search_rejects_overlong_query_recency_dates_mix_and_bad_page() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("no HTTP call expected")

    client = _client(handler)
    with pytest.raises(TinyFishError, match="at most 2000"):
        asyncio.run(client.search("x" * 2001))
    with pytest.raises(TinyFishError, match="cannot be combined"):
        asyncio.run(client.search("go", recency_minutes=60, after_date="2026-01-01"))
    with pytest.raises(TinyFishError, match="between 0 and 10"):
        asyncio.run(client.search("go", page=11))


def test_search_rejects_unexpected_response_shape() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"results": "not-a-list"})

    with pytest.raises(TinyFishError, match="unexpected response shape"):
        asyncio.run(_client(handler).search("go"))


def test_fetch_sends_post_with_urls_and_timeout_budget() -> None:
    seen: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        import json

        seen["method"] = request.method
        seen["headers"] = dict(request.headers)
        seen["payload"] = json.loads(request.content.decode())
        return httpx2.Response(200, json=FETCH_BODY)

    data = asyncio.run(
        _client(handler).fetch(
            ["https://example.com/jobs"],
            purpose="research",
            per_url_timeout_ms=30000,
        )
    )

    assert data == FETCH_BODY
    assert seen["method"] == "POST"
    assert seen["headers"]["x-api-key"] == "[REDACTED]"
    assert seen["payload"]["urls"] == ["https://example.com/jobs"]
    assert seen["payload"]["format"] == "markdown"
    assert seen["payload"]["per_url_timeout_ms"] == 30000


def test_fetch_rejects_empty_and_oversized_url_lists() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("no HTTP call expected")

    client = _client(handler)
    with pytest.raises(TinyFishError, match="At least one URL"):
        asyncio.run(client.fetch([]))
    with pytest.raises(TinyFishError, match="At most 10 URLs"):
        asyncio.run(client.fetch([f"https://example.com/{i}" for i in range(11)]))


def test_auth_and_billing_errors_do_not_retry() -> None:
    bodies = {
        401: {"error": {"code": "INVALID_API_KEY", "message": "bad key"}},
        402: {"error": {"code": "INSUFFICIENT_CREDITS", "message": "no funds"}},
        429: {
            "error": {
                "code": "RATE_LIMIT_EXCEEDED",
                "message": "allowance gone",
                "details": {"reason": "free_allowance_exhausted"},
            }
        },
    }
    for status, body in bodies.items():
        calls: list = []

        def handler(request: httpx2.Request, _s=status, _b=body, _calls=calls) -> httpx2.Response:
            _calls.append(request)
            return httpx2.Response(_s, json=_b)

        with pytest.raises(TinyFishError):
            asyncio.run(_client(handler).search("go"))
        assert len(calls) == 1, f"status {status} must not retry"


def test_unavailable_retries_then_succeeds() -> None:
    calls: list = []

    def handler(request: httpx2.Request, _calls=calls) -> httpx2.Response:
        _calls.append(request)
        if len(_calls) == 1:
            return httpx2.Response(503, json={"error": {"code": "BUSY", "message": "try later"}})
        return httpx2.Response(200, json=SEARCH_BODY)

    data = asyncio.run(_client(handler, max_retries=1).search("go"))
    assert data == SEARCH_BODY
    assert len(calls) == 2


def test_per_minute_rate_limit_does_not_retry() -> None:
    calls: list = []

    def handler(request: httpx2.Request, _calls=calls) -> httpx2.Response:
        _calls.append(request)
        return httpx2.Response(
            429, json={"error": {"code": "RATE_LIMIT_EXCEEDED", "message": "slow down"}}
        )

    with pytest.raises(TinyFishError, match="rate limit"):
        asyncio.run(_client(handler).search("go"))
    assert len(calls) == 1


def test_retry_exhaustion_raises_last_error() -> None:
    calls: list = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(503, json={"error": {"code": "DOWN", "message": "oops"}})

    with pytest.raises(TinyFishError, match="503"):
        asyncio.run(_client(handler, max_retries=1).search("go"))
    assert len(calls) == 2


def test_network_error_retries_then_raises() -> None:
    calls: list = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        raise httpx2.ConnectError("boom", request=request)

    with pytest.raises(TinyFishError, match="request failed"):
        asyncio.run(_client(handler, max_retries=1).search("go"))
    assert len(calls) == 2


def test_timeout_does_not_retry() -> None:
    calls: list = []

    def handler(request: httpx2.Request, _calls=calls) -> httpx2.Response:
        _calls.append(request)
        raise httpx2.ReadTimeout("timed out", request=request)

    with pytest.raises(TinyFishError, match="timed out after 150s"):
        asyncio.run(_client(handler).search("go"))
    assert len(calls) == 1


def test_redirect_loop_and_bad_protocol_do_not_retry() -> None:
    for error in (
        httpx2.TooManyRedirects("loops"),
        httpx2.UnsupportedProtocol("gopher://x.test"),
    ):
        calls: list = []

        def handler(request: httpx2.Request, _calls=calls, _error=error) -> httpx2.Response:
            _calls.append(request)
            raise _error

        with pytest.raises(TinyFishError, match="request failed"):
            asyncio.run(_client(handler).search("go"))
        assert len(calls) == 1


def test_invalid_url_raises_tinyfish_error_without_retry() -> None:
    calls: list = []

    def handler(request: httpx2.Request, _calls=calls) -> httpx2.Response:
        _calls.append(request)
        raise httpx2.InvalidURL("not a url")

    with pytest.raises(TinyFishError, match="Invalid TinyFish URL"):
        asyncio.run(_client(handler).search("go"))
    assert len(calls) == 1


def test_bad_base_url_raises_tinyfish_error() -> None:
    client = _client(lambda request: httpx2.Response(200, json=SEARCH_BODY))
    client.search_base_url = "::bad-url"
    with pytest.raises(TinyFishError, match="Invalid TinyFish URL"):
        asyncio.run(client.search("go"))


def test_client_error_surfaces_status_and_code() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(400, json={"error": {"code": "BAD", "message": "bad query"}})

    with pytest.raises(TinyFishError) as exc_info:
        asyncio.run(_client(handler).search("go"))
    assert exc_info.value.status == 400
    assert exc_info.value.code == "BAD"


def test_non_json_error_body_does_not_retry() -> None:
    calls: list = []

    def handler(request: httpx2.Request, _calls=calls) -> httpx2.Response:
        _calls.append(request)
        return httpx2.Response(500, text="<html>gateway exploded</html>")

    with pytest.raises(TinyFishError, match="500"):
        asyncio.run(_client(handler).search("go"))
    assert len(calls) == 1


def test_fetch_rejects_unexpected_response_shape() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"results": []})

    with pytest.raises(TinyFishError, match="unexpected response shape"):
        asyncio.run(_client(handler).fetch(["https://example.com"]))


def test_rate_limiter_allows_limit_then_frees_up_after_window(
    monkeypatch: MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    limiter = RateLimiter(limit=2, window_seconds=60.0)

    assert limiter.acquire() is None
    assert limiter.acquire() is None
    assert limiter.remaining == 0
    assert limiter.acquire() == pytest.approx(60.0)

    now[0] += 61.0
    assert limiter.remaining == 2
    assert limiter.acquire() is None


def test_search_fails_fast_without_http_call_when_budget_exhausted() -> None:
    calls: list = []

    def handler(request: httpx2.Request, _calls=calls) -> httpx2.Response:
        _calls.append(request)
        return httpx2.Response(200, json=SEARCH_BODY)

    client = _client(handler, search_limiter=RateLimiter(limit=1))
    asyncio.run(client.search("first"))
    with pytest.raises(TinyFishError, match="budget exhausted"):
        asyncio.run(client.search("second"))
    assert len(calls) == 1


def test_fetch_counts_urls_against_budget_and_suggests_fewer() -> None:
    calls: list = []

    def handler(request: httpx2.Request, _calls=calls) -> httpx2.Response:
        _calls.append(request)
        return httpx2.Response(200, json=FETCH_BODY)

    client = _client(handler, fetch_limiter=RateLimiter(limit=2))
    asyncio.run(client.fetch(["https://a.test", "https://b.test"]))
    with pytest.raises(TinyFishError, match="Fetch fewer URLs"):
        asyncio.run(client.fetch(["https://c.test"]))
    assert len(calls) == 1


def test_build_client_refreshes_shared_budgets_from_settings(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("TINYFISH_SEARCH_PER_MINUTE", "10")
    monkeypatch.setenv("TINYFISH_FETCH_URLS_PER_MINUTE", "20")

    client = build_tinyfish_client(Settings())

    assert search_rate_limiter.limit == 10
    assert fetch_rate_limiter.limit == 20
    assert client.search_limiter is search_rate_limiter
    assert client.fetch_limiter is fetch_rate_limiter


def test_ensure_tinyfish_schema_runs_budget_ddl() -> None:
    pool = FakePool()
    asyncio.run(ensure_tinyfish_schema(pool))  # type: ignore[arg-type]

    assert [sql for sql, _ in pool.cursor.executed] == list(TINYFISH_SCHEMA_STATEMENTS)


def test_db_limiter_acquires_under_budget_and_prunes_first() -> None:
    pool = FakePool(fetchone_results=[(29,)])
    limiter = DbRateLimiter(pool, "tinysearch", 30)  # type: ignore[arg-type]

    assert asyncio.run(limiter.acquire()) is None

    statements = [sql for sql, _ in pool.cursor.executed]
    assert "pg_advisory_xact_lock" in statements[0]
    assert statements[1].startswith("DELETE FROM tinyfish_rate_hits")
    assert "SELECT COUNT(*)" in statements[2]
    assert statements[3].startswith("INSERT INTO tinyfish_rate_hits")


def test_db_limiter_returns_wait_without_inserting_when_exhausted() -> None:
    pool = FakePool(fetchone_results=[(30,), (12.5,)])
    limiter = DbRateLimiter(pool, "tinysearch", 30)  # type: ignore[arg-type]

    assert asyncio.run(limiter.acquire()) == 12.5

    statements = [sql for sql, _ in pool.cursor.executed]
    assert not any(sql.startswith("INSERT INTO tinyfish_rate_hits") for sql in statements)
    assert "MIN(hit_at)" in statements[-1]


def test_db_limiter_remaining_counts_current_window() -> None:
    pool = FakePool(fetchone_results=[(27,)])
    limiter = DbRateLimiter(pool, "tinyfetch", 150)  # type: ignore[arg-type]

    assert asyncio.run(limiter.remaining()) == 123


def test_client_with_pool_uses_centralized_search_budget() -> None:
    http_calls = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        http_calls.append(request)
        return httpx2.Response(200, json=SEARCH_BODY)

    transport = httpx2.MockTransport(handler)
    pool = FakePool(fetchone_results=[(0,)])
    client = TinyFishClient(
        api_key="[REDACTED]",
        http_client=httpx2.AsyncClient(transport=transport),
        pool=pool,  # type: ignore[arg-type]
        search_per_minute=30,
        fetch_urls_per_minute=150,
    )

    data = asyncio.run(client.search("backend jobs"))

    assert data["total_results"] == 1
    assert len(http_calls) == 1
    assert any("tinyfish_rate_hits" in sql for sql, _ in pool.cursor.executed), (
        "search must count against the centralized budget"
    )


def test_client_with_pool_fails_fast_on_exhausted_budget_without_http_call() -> None:
    http_calls = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        http_calls.append(request)
        return httpx2.Response(200, json=SEARCH_BODY)

    transport = httpx2.MockTransport(handler)
    pool = FakePool(fetchone_results=[(30,), (5.0,)])
    client = TinyFishClient(
        api_key="[REDACTED]",
        http_client=httpx2.AsyncClient(transport=transport),
        pool=pool,  # type: ignore[arg-type]
        search_per_minute=30,
        fetch_urls_per_minute=150,
    )

    with pytest.raises(TinyFishError, match="budget exhausted"):
        asyncio.run(client.search("backend jobs"))

    assert http_calls == []


def test_client_reuses_one_http_client_across_requests() -> None:
    client = TinyFishClient(api_key="[REDACTED]")

    first, second = client._http(), client._http()

    assert first is second
    asyncio.run(client.aclose())
    # After close, the next request transparently opens a fresh client.
    assert client._http() is not first
    asyncio.run(client.aclose())


@pytest.mark.skipif(not os.environ.get("TINYFISH_API_KEY"), reason="needs a live TinyFish key")
def test_live_search_smoke() -> None:
    """One real TinySearch call. Free-tier safe; skipped without a key."""
    from api.config import Settings
    from providers.tinyfish import build_tinyfish_client

    client = build_tinyfish_client(Settings())
    data = asyncio.run(client.search("software engineer jobs Berlin", recency_minutes=43200))
    assert isinstance(data.get("results"), list)

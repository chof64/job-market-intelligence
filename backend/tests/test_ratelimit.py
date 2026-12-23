"""Tests for per-IP chat rate limiting (sliding window + middleware)."""

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage
from pytest import MonkeyPatch

from api.main import create_app
from api.ratelimit import (
    CHAT_RATE_SCHEMA_STATEMENTS,
    PUBLIC_RATE_LIMITED,
    DbSlidingWindowLimiter,
    SlidingWindowLimiter,
    ensure_chat_rate_schema,
)
from db.lifespan import Database
from tests.conftest import FakeChatModel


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


class FailingPool(FakePool):
    """Pool whose connections always fail (budget fallback path)."""

    @asynccontextmanager
    async def connection(self):  # type: ignore[no-untyped-def]
        raise RuntimeError("database unreachable")
        yield self.conn


def test_sliding_window_allows_budget_then_blocks_until_window_passes() -> None:
    now = [1000.0]
    limiter = SlidingWindowLimiter(2, now_fn=lambda: now[0])

    assert limiter.check("ip") is None
    assert limiter.check("ip") is None
    blocked = limiter.check("ip")
    assert blocked is not None and blocked > 0

    # Other clients keep their own budget.
    assert limiter.check("other") is None

    # After the window passes, budget frees up.
    now[0] += 61.0
    assert limiter.check("ip") is None


def test_sliding_window_bounds_tracked_clients() -> None:
    limiter = SlidingWindowLimiter(100, max_clients=2, now_fn=lambda: 0.0)

    assert limiter.check("a") is None
    assert limiter.check("b") is None
    # Third client evicts the oldest instead of growing forever.
    assert limiter.check("c") is None
    assert len(limiter._hits) == 2


def _post_reply(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
    _ = (messages, tools_bound)
    return AIMessage(content="Hello there")


def _limited_client(monkeypatch: MonkeyPatch, **env: str) -> TestClient:
    monkeypatch.setenv("LLM_API_KEY", "[REDACTED]")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    app = create_app()
    app.state.llm_factory = lambda _settings: FakeChatModel(responder=_post_reply)
    return TestClient(app)


def test_chat_returns_429_after_per_minute_budget_exhausted(
    monkeypatch: MonkeyPatch,
) -> None:
    client = _limited_client(monkeypatch, CHAT_RATE_LIMIT_PER_MINUTE="2")

    assert client.post("/chat", json={"message": "one"}).status_code == 200
    assert client.post("/chat", json={"message": "two"}).status_code == 200

    limited = client.post("/chat", json={"message": "three"})
    assert limited.status_code == 429
    assert limited.json()["detail"] == PUBLIC_RATE_LIMITED
    assert int(limited.headers["Retry-After"]) >= 1


def test_rate_limit_covers_all_chat_routes(monkeypatch: MonkeyPatch) -> None:
    client = _limited_client(monkeypatch, CHAT_RATE_LIMIT_PER_MINUTE="1")

    assert client.post("/chat", json={"message": "one"}).status_code == 200
    # Thread resolve shares the same per-IP budget.
    resolve = client.post("/chat/threads/resolve", json={"thread_ids": []})
    assert resolve.status_code == 429


def test_health_and_root_are_not_rate_limited(monkeypatch: MonkeyPatch) -> None:
    client = _limited_client(monkeypatch, CHAT_RATE_LIMIT_PER_MINUTE="1")

    assert client.post("/chat", json={"message": "one"}).status_code == 200
    assert client.post("/chat", json={"message": "two"}).status_code == 429
    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 200


def test_forwarded_for_is_honored_only_when_trusted(monkeypatch: MonkeyPatch) -> None:
    untrusted = _limited_client(monkeypatch, CHAT_RATE_LIMIT_PER_MINUTE="1")
    assert untrusted.post("/chat", json={"message": "one"}).status_code == 200
    # Spoofed header is ignored: same TestClient IP is still over budget.
    spoofed = untrusted.post(
        "/chat", json={"message": "two"}, headers={"X-Forwarded-For": "9.9.9.9"}
    )
    assert spoofed.status_code == 429


def test_forwarded_for_splits_budgets_behind_trusted_proxy(
    monkeypatch: MonkeyPatch,
) -> None:
    client = _limited_client(
        monkeypatch, CHAT_RATE_LIMIT_PER_MINUTE="1", TRUST_PROXY_HEADERS="true"
    )

    first = client.post("/chat", json={"message": "one"}, headers={"X-Forwarded-For": "1.1.1.1"})
    assert first.status_code == 200
    second = client.post("/chat", json={"message": "two"}, headers={"X-Forwarded-For": "2.2.2.2"})
    assert second.status_code == 200
    repeat = client.post("/chat", json={"message": "three"}, headers={"X-Forwarded-For": "1.1.1.1"})
    assert repeat.status_code == 429


def test_rate_limit_response_carries_no_internal_detail(
    monkeypatch: MonkeyPatch,
) -> None:
    client = _limited_client(monkeypatch, CHAT_RATE_LIMIT_PER_MINUTE="1")
    assert client.post("/chat", json={"message": "one"}).status_code == 200

    limited = client.post("/chat", json={"message": "two"})
    body: dict[str, Any] = limited.json()
    assert set(body) == {"detail"}
    assert "testclient" not in body["detail"]


def test_ensure_chat_rate_schema_runs_budget_ddl() -> None:
    pool = FakePool()
    asyncio.run(ensure_chat_rate_schema(pool))  # type: ignore[arg-type]

    assert [sql for sql, _ in pool.cursor.executed] == list(CHAT_RATE_SCHEMA_STATEMENTS)


def test_db_limiter_allows_under_budget_and_prunes_first() -> None:
    pool = FakePool(fetchone_results=[(1,)])
    limiter = DbSlidingWindowLimiter(pool, 2)  # type: ignore[arg-type]

    assert asyncio.run(limiter.check("1.2.3.4")) is None

    statements = [sql for sql, _ in pool.cursor.executed]
    assert "pg_advisory_xact_lock" in statements[0]
    assert statements[1].startswith("DELETE FROM chat_rate_hits")
    assert "SELECT COUNT(*)" in statements[2]
    assert statements[3].startswith("INSERT INTO chat_rate_hits")


def test_db_limiter_returns_wait_without_inserting_when_exhausted() -> None:
    pool = FakePool(fetchone_results=[(2,), (45.0,)])
    limiter = DbSlidingWindowLimiter(pool, 2)  # type: ignore[arg-type]

    assert asyncio.run(limiter.check("1.2.3.4")) == 45.0

    statements = [sql for sql, _ in pool.cursor.executed]
    assert not any(sql.startswith("INSERT INTO chat_rate_hits") for sql in statements)
    assert "MIN(hit_at)" in statements[-1]


def test_middleware_counts_against_global_budget_when_pool_present(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "[REDACTED]")
    monkeypatch.setenv("CHAT_RATE_LIMIT_PER_MINUTE", "2")
    app = create_app()
    app.state.llm_factory = lambda _settings: FakeChatModel(responder=_post_reply)
    # Interleaved reads: budget check, then turn persist (expiry probe, max seq).
    pool = FakePool(fetchone_results=[(0,), None, (0,), (1,), None, (2,), (2,), (45.0,)])
    app.state.db = Database(pool=pool, checkpointer=app.state.checkpointer)  # type: ignore[arg-type]
    client = TestClient(app)

    assert client.post("/chat", json={"message": "one"}).status_code == 200
    assert client.post("/chat", json={"message": "two"}).status_code == 200

    limited = client.post("/chat", json={"message": "three"})
    assert limited.status_code == 429
    assert limited.json()["detail"] == PUBLIC_RATE_LIMITED

    budget_statements = [sql for sql, _ in pool.cursor.executed if "chat_rate_hits" in sql]
    # Two allowed checks (prune + count + insert) and one exhausted check
    # (prune + count + backoff probe); the advisory lock carries no table name.
    assert len(budget_statements) == 3 + 3 + 3


def test_middleware_falls_back_to_local_limit_when_database_fails(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "[REDACTED]")
    monkeypatch.setenv("CHAT_RATE_LIMIT_PER_MINUTE", "2")
    app = create_app()
    app.state.llm_factory = lambda _settings: FakeChatModel(responder=_post_reply)
    app.state.db = Database(  # type: ignore[arg-type]
        pool=FailingPool(), checkpointer=app.state.checkpointer
    )
    client = TestClient(app)

    # A dead database must not take chat down: turns still run under the
    # per-process fallback budget (persistence best-effort-skips).
    assert client.post("/chat", json={"message": "one"}).status_code == 200
    assert client.post("/chat", json={"message": "two"}).status_code == 200
    assert client.post("/chat", json={"message": "three"}).status_code == 429

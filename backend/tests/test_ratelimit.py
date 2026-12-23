"""Tests for per-IP chat rate limiting (sliding window + middleware)."""

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage
from pytest import MonkeyPatch

from api.main import create_app
from api.ratelimit import PUBLIC_RATE_LIMITED, SlidingWindowLimiter
from db.budgets import (
    CHAT_RATE_SCHEMA_STATEMENTS,
    SlidingWindowBudget,
    ensure_chat_rate_schema,
)
from db.lifespan import Database
from tests.conftest import FakeChatModel
from tests.test_db_chat import FakeCursor, FakePool


class FailingPool(FakePool):
    """Pool whose connections always fail (budget fallback path)."""

    @asynccontextmanager
    async def connection(self):  # type: ignore[no-untyped-def]
        raise RuntimeError("database unreachable")
        yield self.conn


def _budget(pool: FakePool, limit: int, key: str = "1.2.3.4") -> SlidingWindowBudget:
    """Build a chat budget with deterministic (never-prune) sampling."""
    return SlidingWindowBudget(
        pool,  # type: ignore[arg-type]
        table="chat_rate_hits",
        key=key,
        limit=limit,
        global_prune_probability=0.0,
    )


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
    pool = FakePool(FakeCursor(fetchone_results=[(1,)]))
    limiter = _budget(pool, 2)

    assert asyncio.run(limiter.acquire()) is None

    statements = [sql for sql, _ in pool.cursor.executed]
    assert "pg_advisory_xact_lock" in statements[0]
    assert statements[1].startswith("DELETE FROM chat_rate_hits")
    assert "SELECT COUNT(*)" in statements[2]
    assert statements[3].startswith("INSERT INTO chat_rate_hits")


def test_db_limiter_returns_wait_without_inserting_when_exhausted() -> None:
    pool = FakePool(FakeCursor(fetchone_results=[(2,), (45.0,)]))
    limiter = _budget(pool, 2)

    assert asyncio.run(limiter.acquire()) == 45.0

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
    pool = FakePool(
        FakeCursor(fetchone_results=[(0,), None, (0,), (1,), None, (2,), (2,), (45.0,)])
    )
    app.state.db = Database(pool=pool, checkpointer=app.state.checkpointer)  # type: ignore[arg-type]
    client = TestClient(app)

    assert client.post("/chat", json={"message": "one"}).status_code == 200
    assert client.post("/chat", json={"message": "two"}).status_code == 200

    limited = client.post("/chat", json={"message": "three"})
    assert limited.status_code == 429
    assert limited.json()["detail"] == PUBLIC_RATE_LIMITED

    # Both allowed requests recorded their hits globally (the sampled global
    # prune may add statements, but only allowed checks ever insert).
    inserts = [
        sql for sql, _ in pool.cursor.executed if sql.startswith("INSERT INTO chat_rate_hits")
    ]
    assert len(inserts) == 2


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


def test_fallback_continues_mirrored_budget_after_database_dies(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "[REDACTED]")
    monkeypatch.setenv("CHAT_RATE_LIMIT_PER_MINUTE", "2")
    app = create_app()
    app.state.llm_factory = lambda _settings: FakeChatModel(responder=_post_reply)
    # Two allowed turns: budget count, expiry probe, max seq each.
    pool = FakePool(FakeCursor(fetchone_results=[(0,), None, (0,), (1,), None, (2,)]))
    app.state.db = Database(pool=pool, checkpointer=app.state.checkpointer)  # type: ignore[arg-type]
    client = TestClient(app)

    assert client.post("/chat", json={"message": "one"}).status_code == 200
    assert client.post("/chat", json={"message": "two"}).status_code == 200

    # The database dies mid-window: the fallback must continue the mirrored
    # budget (2 used) instead of granting a fresh allowance.
    app.state.db.pool = FailingPool()  # type: ignore[arg-type]
    assert client.post("/chat", json={"message": "three"}).status_code == 429


def test_fallback_warning_logs_once_per_minute(
    monkeypatch: MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "[REDACTED]")
    monkeypatch.setenv("CHAT_RATE_LIMIT_PER_MINUTE", "100")
    app = create_app()
    app.state.llm_factory = lambda _settings: FakeChatModel(responder=_post_reply)
    app.state.db = Database(  # type: ignore[arg-type]
        pool=FailingPool(), checkpointer=app.state.checkpointer
    )
    client = TestClient(app)

    with caplog.at_level(logging.WARNING, logger="api.ratelimit"):
        assert client.post("/chat", json={"message": "one"}).status_code == 200
        assert client.post("/chat", json={"message": "two"}).status_code == 200
        assert client.post("/chat", json={"message": "three"}).status_code == 200

    fallback_warnings = [
        record
        for record in caplog.records
        if "falling back to process-local limit" in record.message
    ]
    assert len(fallback_warnings) == 1

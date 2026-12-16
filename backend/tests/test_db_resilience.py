"""Tests for DB resilience: transient-error retry and restart recovery."""

import asyncio
from typing import Any, Self

import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import errors
from psycopg_pool import PoolClosed, PoolTimeout
from pytest import MonkeyPatch

import db.pool
from db.checkpointer import ResilientAsyncPostgresSaver, create_checkpointer_pool
from db.pool import is_transient_db_error, with_db_retry
from tools.market import _fetch_one


def test_transient_errors_cover_restart_shutdowns() -> None:
    assert is_transient_db_error(errors.AdminShutdown("terminating connection"))
    assert is_transient_db_error(errors.ConnectionFailure("connection failed"))
    assert is_transient_db_error(psycopg.OperationalError("connection lost"))


def test_query_errors_and_pool_state_errors_are_not_transient() -> None:
    assert not is_transient_db_error(errors.UniqueViolation("duplicate key"))
    assert not is_transient_db_error(errors.SyntaxError("bad sql"))
    assert not is_transient_db_error(ValueError("not a db error"))
    assert not is_transient_db_error(PoolTimeout("pool exhausted"))
    assert not is_transient_db_error(PoolClosed("pool is closed"))


def test_retry_returns_first_success_untouched() -> None:
    calls = 0

    @with_db_retry()
    async def succeed(value: str) -> str:
        nonlocal calls
        calls += 1
        return value

    async def run() -> None:
        assert await succeed("ok") == "ok"

    asyncio.run(run())
    assert calls == 1
    assert succeed.__name__ == "succeed"


def test_retry_recovers_after_transient_failures() -> None:
    calls = 0

    @with_db_retry(base_delay_seconds=0.0)
    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise errors.AdminShutdown("terminating connection")
        return "recovered"

    async def run() -> None:
        assert await flaky() == "recovered"

    asyncio.run(run())
    assert calls == 3


def test_retry_gives_up_and_reraises_after_attempts() -> None:
    calls = 0

    @with_db_retry(attempts=2, base_delay_seconds=0.0)
    async def down() -> str:
        nonlocal calls
        calls += 1
        raise errors.ConnectionFailure("connection refused")

    async def run() -> None:
        with pytest.raises(errors.ConnectionFailure):
            await down()

    asyncio.run(run())
    assert calls == 2


def test_retry_does_not_retry_query_errors() -> None:
    calls = 0

    @with_db_retry(base_delay_seconds=0.0)
    async def bad_query() -> str:
        nonlocal calls
        calls += 1
        raise errors.UniqueViolation("duplicate key")

    async def run() -> None:
        with pytest.raises(errors.UniqueViolation):
            await bad_query()

    asyncio.run(run())
    assert calls == 1


class _RestartCursor:
    """Cursor whose first execute fails like a DB restart, then succeeds."""

    def __init__(self, pool: "_RestartPool") -> None:
        self._pool = pool

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        _ = (sql, params)
        if not self._pool.outage_over:
            self._pool.outage_over = True
            raise errors.AdminShutdown("terminating connection due to administrator command")

    async def fetchone(self) -> tuple[str]:
        return ("ok-row",)


class _RestartConn:
    def __init__(self, pool: "_RestartPool") -> None:
        self._pool = pool

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def cursor(self) -> _RestartCursor:
        return _RestartCursor(self._pool)


class _RestartPool:
    """Pool whose first checkout hits a simulated restart, then recovers."""

    def __init__(self) -> None:
        self.outage_over = False

    def connection(self) -> Any:
        pool = self

        class _Ctx:
            async def __aenter__(self) -> _RestartConn:
                return _RestartConn(pool)

            async def __aexit__(self, *exc: object) -> bool:
                return False

        return _Ctx()


def test_tool_query_survives_split_second_restart(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(db.pool, "DB_RETRY_BASE_DELAY_SECONDS", 0.0)

    async def run() -> None:
        assert await _fetch_one(_RestartPool(), "SELECT 1") == ("ok-row",)  # type: ignore[arg-type]

    asyncio.run(run())


def test_checkpointer_pool_uses_autocommit() -> None:
    """Checkpointer migrations (CREATE INDEX CONCURRENTLY) forbid transaction blocks."""
    pool = create_checkpointer_pool("postgresql://u:p@localhost:5432/db")
    assert pool.kwargs["autocommit"] is True


@pytest.mark.parametrize(
    ("method", "args", "result"),
    [
        ("setup", (), None),
        ("aget_tuple", ({"configurable": {"thread_id": "t"}},), None),
        (
            "aput",
            ({"configurable": {"thread_id": "t"}}, {"id": "c"}, {}, {}),
            {"configurable": {"thread_id": "t"}},
        ),
        ("aput_writes", ({"configurable": {"thread_id": "t"}}, [], "task-1", ""), None),
    ],
)
def test_resilient_saver_retries_transient_errors(
    monkeypatch: MonkeyPatch, method: str, args: tuple[Any, ...], result: Any
) -> None:
    """Each hot-path saver method survives one restart blip, then succeeds."""
    monkeypatch.setattr(db.pool, "DB_RETRY_BASE_DELAY_SECONDS", 0.0)
    calls = 0

    async def flaky(self: Any, *call_args: Any, **kwargs: Any) -> Any:
        _ = (self, kwargs)
        nonlocal calls
        calls += 1
        assert call_args == args
        if calls == 1:
            raise errors.AdminShutdown("terminating connection due to administrator command")
        return result

    monkeypatch.setattr(AsyncPostgresSaver, method, flaky)

    async def run() -> None:
        saver = ResilientAsyncPostgresSaver(conn=object())  # type: ignore[arg-type]
        assert await getattr(saver, method)(*args) == result

    asyncio.run(run())
    assert calls == 2


def test_resilient_saver_does_not_retry_query_errors(monkeypatch: MonkeyPatch) -> None:
    calls = 0

    async def bad_query(self: Any, config: Any) -> Any:
        _ = (self, config)
        nonlocal calls
        calls += 1
        raise errors.UniqueViolation("duplicate key")

    monkeypatch.setattr(AsyncPostgresSaver, "aget_tuple", bad_query)

    async def run() -> None:
        saver = ResilientAsyncPostgresSaver(conn=object())  # type: ignore[arg-type]
        with pytest.raises(errors.UniqueViolation):
            await saver.aget_tuple({"configurable": {"thread_id": "t"}})

    asyncio.run(run())
    assert calls == 1

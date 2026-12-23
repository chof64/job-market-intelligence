"""Tests for the Postgres connector lifespan (pool plus checkpointer)."""

import asyncio
import os
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from psycopg_pool import PoolTimeout
from pytest import MonkeyPatch

import db.lifespan
from api.config import Settings
from api.main import create_app
from db import database_lifespan
from db.pool import check_connection, create_pool


@pytest.fixture(autouse=True)
def _clean_database_env(monkeypatch: MonkeyPatch) -> None:
    """Strip ambient DATABASE_* vars so each test starts unconfigured."""
    for key in [k for k in os.environ if k.upper().startswith("DATABASE_")]:
        monkeypatch.delenv(key, raising=False)


def test_lifespan_without_database_uses_memory() -> None:
    async def run() -> None:
        async with database_lifespan(Settings()) as handles:
            assert handles.pool is None
            assert isinstance(handles.checkpointer, InMemorySaver)

    asyncio.run(run())


def test_check_connection_raises_pool_timeout_when_unreachable() -> None:
    async def run() -> None:
        pool = create_pool("postgresql://u:p@127.0.0.1:1/db", timeout=0.5)
        await pool.open()
        try:
            with pytest.raises(PoolTimeout):
                await check_connection(pool)
        finally:
            await pool.close()

    asyncio.run(run())


def test_lifespan_with_unreachable_database_raises(monkeypatch: MonkeyPatch) -> None:
    real_create_pool = db.lifespan.create_pool

    def fast_pool(conninfo: str, **kwargs: Any) -> Any:
        # Same real pool path, just a shorter wait for the refused connection.
        return real_create_pool(conninfo, **{**kwargs, "timeout": 0.5})

    def fast_checkpointer_pool(conninfo: str) -> Any:
        return real_create_pool(conninfo, min_size=1, max_size=5, timeout=0.5)

    monkeypatch.setattr(db.lifespan, "create_pool", fast_pool)
    monkeypatch.setattr(db.lifespan, "create_checkpointer_pool", fast_checkpointer_pool)
    settings = Settings(database_url="postgresql://u:p@127.0.0.1:1/db")

    async def run() -> None:
        with pytest.raises(PoolTimeout):
            async with database_lifespan(settings):
                pass

    asyncio.run(run())


def test_lifespan_with_database_opens_pool_and_runs_setup(monkeypatch: MonkeyPatch) -> None:
    events: list[str] = []
    conninfo = "postgresql://postgres:postgres@localhost:5432/jmi"

    class FakePool:
        kind = "app"

        def __init__(self, url: str, **kwargs: Any) -> None:
            self.url = url
            self.kwargs = kwargs

        async def open(self) -> None:
            events.append(f"{self.kind}:open")

        async def close(self) -> None:
            events.append(f"{self.kind}:close")

    class FakeCheckpointerPool(FakePool):
        kind = "checkpointer"

    checkpointer_pools: list[FakeCheckpointerPool] = []

    def fake_create_checkpointer_pool(url: str) -> FakeCheckpointerPool:
        pool = FakeCheckpointerPool(url)
        checkpointer_pools.append(pool)
        return pool

    async def fake_check(pool: Any) -> None:
        _ = pool
        events.append("check")

    async def fake_schema(pool: Any) -> None:
        _ = pool
        events.append("jobs_schema")

    async def fake_analysis_schema(pool: Any) -> None:
        _ = pool
        events.append("analysis_schema")

    async def fake_rollups_schema(pool: Any) -> None:
        _ = pool
        events.append("rollups_schema")

    async def fake_chat_schema(pool: Any) -> None:
        _ = pool
        events.append("chat_schema")

    async def fake_trgm_schema(pool: Any) -> None:
        _ = pool
        events.append("trgm_schema")

    async def fake_tinyfish_schema(pool: Any) -> None:
        _ = pool
        events.append("tinyfish_schema")

    async def fake_rate_schema(pool: Any) -> None:
        _ = pool
        events.append("rate_schema")

    class FakeSaver:
        def __init__(self, conn: Any) -> None:
            self.conn = conn
            events.append("saver:built")

        async def setup(self) -> None:
            events.append("setup")

    monkeypatch.setattr(db.lifespan, "create_pool", FakePool)
    monkeypatch.setattr(db.lifespan, "create_checkpointer_pool", fake_create_checkpointer_pool)
    monkeypatch.setattr(db.lifespan, "check_connection", fake_check)
    monkeypatch.setattr(db.lifespan, "ensure_jobs_schema", fake_schema)
    monkeypatch.setattr(db.lifespan, "ensure_trgm_search_indexes", fake_trgm_schema)
    monkeypatch.setattr(db.lifespan, "ensure_analysis_schema", fake_analysis_schema)
    monkeypatch.setattr(db.lifespan, "ensure_rollups_schema", fake_rollups_schema)
    monkeypatch.setattr(db.lifespan, "ensure_chat_schema", fake_chat_schema)
    monkeypatch.setattr(db.lifespan, "ensure_tinyfish_schema", fake_tinyfish_schema)
    monkeypatch.setattr(db.lifespan, "ensure_chat_rate_schema", fake_rate_schema)
    monkeypatch.setattr(db.lifespan, "ResilientAsyncPostgresSaver", FakeSaver)

    settings = Settings(
        database_url=conninfo,
        database_pool_min_size=2,
        database_pool_max_size=7,
    )

    async def run() -> None:
        async with database_lifespan(settings) as handles:
            assert isinstance(handles.pool, FakePool)
            assert handles.pool.url == conninfo
            assert handles.pool.kwargs["min_size"] == 2
            assert handles.pool.kwargs["max_size"] == 7
            assert isinstance(handles.checkpointer, FakeSaver)
            # The saver must bind to the dedicated pool, not a lifetime connection.
            assert handles.checkpointer.conn is checkpointer_pools[0]

    asyncio.run(run())
    assert events == [
        "app:open",
        "checkpointer:open",
        "check",
        "jobs_schema",
        "trgm_schema",
        "analysis_schema",
        "rollups_schema",
        "chat_schema",
        "tinyfish_schema",
        "rate_schema",
        "saver:built",
        "setup",
        "checkpointer:close",
        "app:close",
    ]


def test_lifespan_with_split_urls_uses_pooled_for_runtime_direct_for_migrations(
    monkeypatch: MonkeyPatch,
) -> None:
    events: list[str] = []
    direct = "postgresql://postgres:postgres@localhost:5432/jmi"
    pooled = "postgresql://postgres:postgres@localhost:6543/jmi"

    class FakePool:
        kind = "app"

        def __init__(self, url: str, **kwargs: Any) -> None:
            self.url = url
            self.kwargs = kwargs

        async def open(self) -> None:
            events.append(f"{self.kind}:{self.url}:open")

        async def close(self) -> None:
            events.append(f"{self.kind}:{self.url}:close")

    class FakeCheckpointerPool(FakePool):
        kind = "checkpointer"

    checkpointer_pools: list[FakeCheckpointerPool] = []

    def fake_create_checkpointer_pool(url: str) -> FakeCheckpointerPool:
        pool = FakeCheckpointerPool(url)
        checkpointer_pools.append(pool)
        return pool

    async def fake_check(pool: Any) -> None:
        events.append(f"check:{pool.url}")

    async def fake_schema(name: str, pool: Any) -> None:
        events.append(f"{name}:{pool.url}")

    class FakeSaver:
        def __init__(self, conn: Any) -> None:
            self.conn = conn
            events.append(f"saver:built:{conn.url}")

        async def setup(self) -> None:
            events.append(f"setup:{self.conn.url}")

    monkeypatch.setattr(db.lifespan, "create_pool", FakePool)
    monkeypatch.setattr(db.lifespan, "create_checkpointer_pool", fake_create_checkpointer_pool)
    monkeypatch.setattr(db.lifespan, "check_connection", fake_check)
    monkeypatch.setattr(
        db.lifespan, "ensure_jobs_schema", lambda pool: fake_schema("jobs_schema", pool)
    )
    monkeypatch.setattr(
        db.lifespan, "ensure_trgm_search_indexes", lambda pool: fake_schema("trgm_schema", pool)
    )
    monkeypatch.setattr(
        db.lifespan, "ensure_analysis_schema", lambda pool: fake_schema("analysis_schema", pool)
    )
    monkeypatch.setattr(
        db.lifespan, "ensure_rollups_schema", lambda pool: fake_schema("rollups_schema", pool)
    )
    monkeypatch.setattr(
        db.lifespan, "ensure_chat_schema", lambda pool: fake_schema("chat_schema", pool)
    )
    monkeypatch.setattr(
        db.lifespan, "ensure_tinyfish_schema", lambda pool: fake_schema("tinyfish_schema", pool)
    )
    monkeypatch.setattr(
        db.lifespan, "ensure_chat_rate_schema", lambda pool: fake_schema("rate_schema", pool)
    )
    monkeypatch.setattr(db.lifespan, "ResilientAsyncPostgresSaver", FakeSaver)

    settings = Settings(database_url=direct, database_pooled_url=pooled)

    async def run() -> None:
        async with database_lifespan(settings) as handles:
            assert isinstance(handles.pool, FakePool)
            assert handles.pool.url == pooled
            assert isinstance(handles.checkpointer, FakeSaver)
            # The runtime saver binds to the pooled checkpointer pool.
            assert handles.checkpointer.conn is checkpointer_pools[0]
            assert handles.checkpointer.conn.url == pooled

    asyncio.run(run())
    assert events == [
        f"app:{pooled}:open",
        f"checkpointer:{pooled}:open",
        f"check:{pooled}",
        f"app:{direct}:open",
        f"jobs_schema:{direct}",
        f"trgm_schema:{direct}",
        f"analysis_schema:{direct}",
        f"rollups_schema:{direct}",
        f"chat_schema:{direct}",
        f"tinyfish_schema:{direct}",
        f"rate_schema:{direct}",
        f"app:{direct}:close",
        f"checkpointer:{direct}:open",
        f"saver:built:{direct}",
        f"setup:{direct}",
        f"checkpointer:{direct}:close",
        f"saver:built:{pooled}",
        f"checkpointer:{pooled}:close",
        f"app:{pooled}:close",
    ]


def test_app_lifespan_without_database_keeps_memory_checkpointer() -> None:
    app = create_app()
    with TestClient(app) as client:
        response = client.get("/health")
        assert response.status_code == 200
        assert app.state.db.pool is None
        assert isinstance(app.state.checkpointer, InMemorySaver)

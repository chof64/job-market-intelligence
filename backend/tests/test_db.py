"""Tests for the Postgres connector lifespan (pool plus checkpointer)."""

import asyncio
import os
from contextlib import asynccontextmanager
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

    monkeypatch.setattr(db.lifespan, "create_pool", fast_pool)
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
        def __init__(self, url: str, **kwargs: Any) -> None:
            self.url = url
            self.kwargs = kwargs

        async def open(self) -> None:
            events.append("open")

        async def close(self) -> None:
            events.append("close")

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

    class FakeSaver:
        async def setup(self) -> None:
            events.append("setup")

    fake_saver = FakeSaver()

    class FakeSaverType:
        @classmethod
        @asynccontextmanager
        async def from_conn_string(cls, url: str):  # type: ignore[no-untyped-def]
            _ = cls
            events.append(f"saver:{url}")
            yield fake_saver

    monkeypatch.setattr(db.lifespan, "create_pool", FakePool)
    monkeypatch.setattr(db.lifespan, "check_connection", fake_check)
    monkeypatch.setattr(db.lifespan, "ensure_jobs_schema", fake_schema)
    monkeypatch.setattr(db.lifespan, "ensure_analysis_schema", fake_analysis_schema)
    monkeypatch.setattr(db.lifespan, "ensure_rollups_schema", fake_rollups_schema)
    monkeypatch.setattr(db.lifespan, "AsyncPostgresSaver", FakeSaverType)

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
            assert handles.checkpointer is fake_saver

    asyncio.run(run())
    assert events == [
        "open",
        "check",
        "jobs_schema",
        "analysis_schema",
        "rollups_schema",
        f"saver:{conninfo}",
        "setup",
        "close",
    ]


def test_app_lifespan_without_database_keeps_memory_checkpointer() -> None:
    app = create_app()
    with TestClient(app) as client:
        response = client.get("/health")
        assert response.status_code == 200
        assert app.state.db.pool is None
        assert isinstance(app.state.checkpointer, InMemorySaver)

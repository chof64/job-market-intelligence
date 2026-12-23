"""Database lifecycle: pool plus LangGraph checkpointer for the app lifetime."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from psycopg_pool import AsyncConnectionPool

from api.config import Settings
from api.ratelimit import ensure_chat_rate_schema
from db.analysis import ensure_analysis_schema
from db.chat import ensure_chat_schema
from db.checkpointer import ResilientAsyncPostgresSaver, create_checkpointer_pool
from db.jobs import ensure_jobs_schema, ensure_trgm_search_indexes
from db.pool import check_connection, create_pool
from db.rollups import ensure_rollups_schema
from providers.tinyfish import ensure_tinyfish_schema

logger = logging.getLogger(__name__)


@dataclass
class Database:
    """Live database handles held by the app for its whole lifetime."""

    pool: AsyncConnectionPool | None
    checkpointer: BaseCheckpointSaver[Any]


@asynccontextmanager
async def database_lifespan(settings: Settings) -> AsyncIterator[Database]:
    """Open the pool and checkpointer, or yield in-memory defaults when unconfigured.

    When a database is configured, a startup failure to reach Postgres raises
    here so the app fails fast instead of silently running without persistence.
    Normal operations run on the pooled connection string while migrations/DDL
    run on the direct connection string.
    """
    if not settings.database_configured:
        logger.info("No database configured; using in-memory checkpointer")
        yield Database(pool=None, checkpointer=InMemorySaver())
        return

    direct_url = settings.resolved_database_url
    pooled_url = settings.resolved_pooled_database_url
    pool = create_pool(
        pooled_url,
        min_size=settings.database_pool_min_size,
        max_size=settings.database_pool_max_size,
    )
    await pool.open()
    try:
        # Dedicated pool (not from_conn_string's single lifetime connection)
        # so a Postgres restart only breaks checked-out connections, which
        # the pool discards and replaces instead of wedging the app.
        checkpointer_pool = create_checkpointer_pool(pooled_url)
        await checkpointer_pool.open()
        try:
            await check_connection(pool)
            if direct_url == pooled_url:
                await _ensure_app_schema(pool)
                checkpointer = ResilientAsyncPostgresSaver(checkpointer_pool)
                # Idempotent: creates checkpoint tables and applies pending migrations.
                await checkpointer.setup()
            else:
                # DDL bypasses the server-side pooler: some statements (e.g.
                # CREATE INDEX CONCURRENTLY in checkpointer.setup()) cannot run
                # through transaction-mode pooling.
                await _ensure_app_schema_on_direct(direct_url)
                migration_cp_pool = create_checkpointer_pool(direct_url)
                await migration_cp_pool.open()
                try:
                    await ResilientAsyncPostgresSaver(migration_cp_pool).setup()
                finally:
                    await migration_cp_pool.close()
                checkpointer = ResilientAsyncPostgresSaver(checkpointer_pool)
            logger.info("Postgres checkpointer ready")
            yield Database(pool=pool, checkpointer=checkpointer)
        finally:
            await checkpointer_pool.close()
    finally:
        await pool.close()


async def _ensure_app_schema(pool: AsyncConnectionPool) -> None:
    """Apply idempotent app DDL (jobs, analysis, rollup, chat, and budget tables)."""
    await ensure_jobs_schema(pool)
    await ensure_trgm_search_indexes(pool)
    await ensure_analysis_schema(pool)
    await ensure_rollups_schema(pool)
    await ensure_chat_schema(pool)
    await ensure_tinyfish_schema(pool)
    await ensure_chat_rate_schema(pool)


async def _ensure_app_schema_on_direct(direct_url: str) -> None:
    """Apply app DDL over a short-lived direct connection, bypassing the pooler."""
    migration_pool = create_pool(direct_url, min_size=1, max_size=1)
    await migration_pool.open()
    try:
        await _ensure_app_schema(migration_pool)
    finally:
        await migration_pool.close()

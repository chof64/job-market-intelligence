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
from db.analysis import ensure_analysis_schema
from db.checkpointer import ResilientAsyncPostgresSaver, create_checkpointer_pool
from db.jobs import ensure_jobs_schema
from db.pool import check_connection, create_pool
from db.rollups import ensure_rollups_schema

logger = logging.getLogger(__name__)


@dataclass
class Database:
    """Live database handles held by the app for its whole lifetime."""

    pool: AsyncConnectionPool | None
    checkpointer: BaseCheckpointSaver[Any]


@asynccontextmanager
async def database_lifespan(settings: Settings) -> AsyncIterator[Database]:
    """Open the pool and checkpointer, or yield in-memory defaults when unconfigured.

    When DATABASE_URL is set, a startup failure to reach Postgres raises here
    so the app fails fast instead of silently running without persistence.
    """
    if not settings.database_configured:
        logger.info("DATABASE_URL is not set; using in-memory checkpointer")
        yield Database(pool=None, checkpointer=InMemorySaver())
        return

    pool = create_pool(
        settings.resolved_database_url,
        min_size=settings.database_pool_min_size,
        max_size=settings.database_pool_max_size,
    )
    await pool.open()
    try:
        # Dedicated pool (not from_conn_string's single lifetime connection)
        # so a Postgres restart only breaks checked-out connections, which
        # the pool discards and replaces instead of wedging the app.
        checkpointer_pool = create_checkpointer_pool(settings.resolved_database_url)
        await checkpointer_pool.open()
        try:
            await check_connection(pool)
            await ensure_jobs_schema(pool)
            await ensure_analysis_schema(pool)
            await ensure_rollups_schema(pool)
            checkpointer = ResilientAsyncPostgresSaver(checkpointer_pool)
            # Idempotent: creates checkpoint tables and applies pending migrations.
            await checkpointer.setup()
            logger.info("Postgres checkpointer ready")
            yield Database(pool=pool, checkpointer=checkpointer)
        finally:
            await checkpointer_pool.close()
    finally:
        await pool.close()

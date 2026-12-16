"""Pool-backed LangGraph checkpointer that survives Postgres restarts.

AsyncPostgresSaver.from_conn_string holds a single connection for the whole
app lifetime, so one database restart wedges every later chat turn at
checkpoint load until the app itself restarts. This module instead binds the
saver to a small connection pool (broken connections are discarded and
replaced on next checkout) and retries the turn hot path through split-second
outages.
"""

from collections.abc import Sequence
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool

from db.pool import create_pool, with_db_retry

# Checkpoint ops are tiny point reads/writes, one short checkout at a time.
CHECKPOINTER_POOL_MIN_SIZE = 1
CHECKPOINTER_POOL_MAX_SIZE = 5


def create_checkpointer_pool(conninfo: str) -> AsyncConnectionPool:
    """Create a closed pool for the checkpointer; the lifespan opens it."""
    return create_pool(
        conninfo,
        min_size=CHECKPOINTER_POOL_MIN_SIZE,
        max_size=CHECKPOINTER_POOL_MAX_SIZE,
        # Mirror from_conn_string's autocommit connection: checkpointer
        # migrations (CREATE INDEX CONCURRENTLY) and plain-cursor reads
        # assume no ambient transaction block.
        autocommit=True,
    )


class ResilientAsyncPostgresSaver(AsyncPostgresSaver):
    """AsyncPostgresSaver that retries transient connection errors.

    Wraps setup plus the turn hot path (aget_tuple/aput/aput_writes, which
    is everything ainvoke/astream calls). Writes are upserts on
    LangGraph-assigned checkpoint ids, so a retry after a dropped
    connection is idempotent. alist is deliberately unwrapped: it returns
    a lazy async generator whose body would escape call-time retry, and it
    is only used for history inspection, never for running turns.
    """

    @with_db_retry(operation="checkpointer setup")
    async def setup(self) -> None:
        await super().setup()

    @with_db_retry(operation="checkpointer load")
    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return await super().aget_tuple(config)

    @with_db_retry(operation="checkpointer save")
    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return await super().aput(config, checkpoint, metadata, new_versions)

    @with_db_retry(operation="checkpointer save writes")
    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await super().aput_writes(config, writes, task_id, task_path)

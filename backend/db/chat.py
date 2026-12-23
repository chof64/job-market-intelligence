"""PostgreSQL storage for unlisted chat threads and per-thread history.

Each thread is one UUIDv4 id shared with the LangGraph checkpointer. Threads
are unlisted: there is no global list endpoint, only single-thread fetch and
batch resolve of caller-known ids. Any fetch or new turn bumps
``last_active_at``; threads idle past the retention window are deleted with
their messages and LangGraph checkpoints.
"""

import asyncio
import json
import logging
from typing import Any

from psycopg import errors as psycopg_errors
from psycopg_pool import AsyncConnectionPool

from db.pool import with_db_retry
from schemas.chat import (
    ChatHistoryMessage,
    ChatThreadHistory,
    ChatThreadSummary,
)

logger = logging.getLogger(__name__)

# Idempotent DDL statements run at app startup (matching ensure_jobs_schema).
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS chat_threads (
        thread_id UUID PRIMARY KEY,
        title TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        last_active_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        message_count INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_chat_threads_last_active
        ON chat_threads (last_active_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS chat_messages (
        id BIGSERIAL PRIMARY KEY,
        thread_id UUID NOT NULL REFERENCES chat_threads(thread_id) ON DELETE CASCADE,
        seq INTEGER NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        blocks JSONB NOT NULL DEFAULT '[]'::jsonb,
        next_prompts TEXT[] NOT NULL DEFAULT '{}',
        tools_used TEXT[] NOT NULL DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (thread_id, seq)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_chat_messages_thread_seq
        ON chat_messages (thread_id, seq)
    """,
)

UPSERT_THREAD_SQL = """
INSERT INTO chat_threads (thread_id, title, last_active_at, message_count)
VALUES (%s::uuid, %s, NOW(), 2)
ON CONFLICT (thread_id) DO UPDATE SET
    last_active_at = NOW(),
    message_count = chat_threads.message_count + 2
"""

RESERVE_THREAD_SQL = """
INSERT INTO chat_threads (thread_id, title, last_active_at, message_count)
VALUES (%s::uuid, %s, NOW(), 0)
ON CONFLICT (thread_id) DO NOTHING
"""

MAX_SEQ_SQL = "SELECT COALESCE(MAX(seq), 0) FROM chat_messages WHERE thread_id = %s::uuid"

INSERT_MESSAGE_SQL = """
INSERT INTO chat_messages (thread_id, role, seq, content, blocks, next_prompts, tools_used)
VALUES (%s::uuid, %s, %s, %s, %s::jsonb, %s, %s)
"""

GET_THREAD_SQL = """
SELECT thread_id, title, created_at, last_active_at, message_count
FROM chat_threads
WHERE thread_id = %s::uuid
"""

TOUCH_THREAD_SQL = "UPDATE chat_threads SET last_active_at = NOW() WHERE thread_id = %s::uuid"

GET_MESSAGES_SQL = """
SELECT seq, role, content, blocks, next_prompts, tools_used, created_at
FROM chat_messages
WHERE thread_id = %s::uuid
ORDER BY seq ASC
"""

RESOLVE_THREADS_SQL = """
SELECT thread_id, title, last_active_at, message_count
FROM chat_threads
WHERE thread_id = ANY(%s::uuid[])
  AND message_count > 0
"""

DELETE_THREAD_SQL = "DELETE FROM chat_threads WHERE thread_id = %s::uuid"

GET_LAST_ACTIVE_SQL = "SELECT last_active_at FROM chat_threads WHERE thread_id = %s::uuid"

DELETE_EXPIRED_SQL = """
DELETE FROM chat_threads
WHERE last_active_at < NOW() - (%s * INTERVAL '1 day')
RETURNING thread_id
"""

# Max title length for sidebar display; truncation keeps the first line only.
TITLE_MAX_LENGTH = 80

# Concurrent turns on one thread (two tabs) can collide on seq assignment;
# the UNIQUE(thread_id, seq) constraint makes a recompute-and-retry safe.
SAVE_TURN_MAX_ATTEMPTS = 3


def derive_thread_title(first_message: str) -> str:
    """Derive a sidebar title from the thread's first user message."""
    first_line = first_message.strip().splitlines()[0] if first_message.strip() else "New chat"
    if len(first_line) <= TITLE_MAX_LENGTH:
        return first_line
    return first_line[: TITLE_MAX_LENGTH - 1].rstrip() + "…"


async def ensure_chat_schema(pool: AsyncConnectionPool) -> None:
    """Create chat_threads and chat_messages tables and indexes if absent."""
    async with pool.connection() as conn, conn.transaction():
        for statement in SCHEMA_STATEMENTS:
            await conn.execute(statement)


@with_db_retry(operation="checkpointer delete thread")
async def _adelete_thread(checkpointer: Any, thread_id: str) -> None:
    """Delete one thread's checkpoints, retrying transient connection errors."""
    await checkpointer.adelete_thread(thread_id)


async def delete_thread_checkpoints(checkpointer: Any | None, thread_id: str) -> None:
    """Best-effort removal of one thread's LangGraph checkpoints."""
    delete_thread = getattr(checkpointer, "adelete_thread", None)
    if checkpointer is None or not callable(delete_thread):
        return
    try:
        await _adelete_thread(checkpointer, thread_id)
    except Exception:  # noqa: BLE001 - checkpoint cleanup must never fail expiry
        logger.warning("Failed to delete checkpoints for thread %s", thread_id)


async def _expire_thread_if_stale(
    pool: AsyncConnectionPool,
    thread_id: str,
    *,
    retention_days: float,
    checkpointer: Any | None,
) -> bool:
    """Delete a thread past retention with its checkpoints; return True if expired."""
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(GET_LAST_ACTIVE_SQL, (thread_id,))
        row = await cur.fetchone()
        if row is None or not _is_expired(row[0], retention_days):
            return False
        await cur.execute(DELETE_THREAD_SQL, (thread_id,))
    await delete_thread_checkpoints(checkpointer, thread_id)
    return True


async def reserve_chat_thread(
    pool: AsyncConnectionPool,
    thread_id: str,
    title: str,
) -> None:
    """Create a zero-message thread row so every checkpoint has retention cover.

    Called at turn start, before the graph runs: turns that fail or abort
    before their first persist would otherwise leave checkpoints with no
    chat_threads row for the expiry sweep to find. Resolve omits zero-message
    rows, so failed starts never surface in the sidebar.
    """
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(RESERVE_THREAD_SQL, (thread_id, title))


async def save_chat_turn(
    pool: AsyncConnectionPool,
    *,
    thread_id: str,
    user_message: str,
    assistant_message: str,
    retention_days: float,
    checkpointer: Any | None = None,
    blocks: list[dict[str, Any]] | None = None,
    next_prompts: list[str] | None = None,
    tools_used: list[str] | None = None,
) -> None:
    """Persist one completed turn (user + assistant) and bump thread activity.

    Creates the thread on first turn with a title derived from the user's
    message. A thread past retention restarts fresh: the stale row, messages,
    and checkpoints are deleted before the turn is written. Retries seq
    assignment on unique conflicts from concurrent turns.
    """
    await _expire_thread_if_stale(
        pool, thread_id, retention_days=retention_days, checkpointer=checkpointer
    )
    blocks_payload = json.dumps(blocks or [])
    prompts = next_prompts or []
    tools = tools_used or []
    title = derive_thread_title(user_message)
    last_error: Exception | None = None
    for _ in range(SAVE_TURN_MAX_ATTEMPTS):
        try:
            async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                await cur.execute(UPSERT_THREAD_SQL, (thread_id, title))
                await cur.execute(MAX_SEQ_SQL, (thread_id,))
                row = await cur.fetchone()
                base_seq = int(row[0]) if row is not None else 0
                await cur.execute(
                    INSERT_MESSAGE_SQL,
                    (thread_id, "user", base_seq + 1, user_message, "[]", [], []),
                )
                await cur.execute(
                    INSERT_MESSAGE_SQL,
                    (
                        thread_id,
                        "assistant",
                        base_seq + 2,
                        assistant_message,
                        blocks_payload,
                        prompts,
                        tools,
                    ),
                )
            return
        except psycopg_errors.UniqueViolation as exc:
            # Another turn committed a higher seq first; recompute and retry.
            last_error = exc
            continue
    assert last_error is not None
    raise last_error


def _is_expired(last_active_at: Any, retention_days: float) -> bool:
    """Return whether last_active_at falls outside the retention window.

    Compares in Python against UTC now so callers share one expiry rule.
    """
    from datetime import UTC, datetime, timedelta

    if last_active_at is None:
        return False
    seen = last_active_at
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    return seen < datetime.now(UTC) - timedelta(days=retention_days)


def _decode_history_message(row: Any) -> ChatHistoryMessage:
    """Decode one chat_messages row into a ChatHistoryMessage, tolerating bad blocks."""
    seq, role, content, blocks, next_prompts, tools_used, created_at = row
    raw_blocks = blocks if isinstance(blocks, list) else []
    try:
        message = ChatHistoryMessage(
            seq=int(seq),
            role=role,
            content=content,
            blocks=raw_blocks,
            next_prompts=list(next_prompts or []),
            tools_used=list(tools_used or []),
            created_at=created_at,
        )
    except Exception:  # noqa: BLE001 - history reads must never fail on bad blocks
        # A malformed blocks payload must never hide the message content.
        message = ChatHistoryMessage(
            seq=int(seq),
            role=role,
            content=content,
            blocks=[],
            next_prompts=list(next_prompts or []),
            tools_used=list(tools_used or []),
            created_at=created_at,
        )
    return message


async def get_thread_history(
    pool: AsyncConnectionPool,
    thread_id: str,
    *,
    retention_days: float,
    checkpointer: Any | None = None,
) -> ChatThreadHistory | None:
    """Fetch one thread with ordered messages, bumping last_active_at.

    Returns None when the thread is missing or past retention (expired threads
    are deleted with their checkpoints instead of resurrected by the fetch).
    """
    if await _expire_thread_if_stale(
        pool, thread_id, retention_days=retention_days, checkpointer=checkpointer
    ):
        return None
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(GET_THREAD_SQL, (thread_id,))
        thread_row = await cur.fetchone()
        if thread_row is None:
            return None
        db_thread_id, title, created_at, last_active_at, message_count = thread_row
        await cur.execute(TOUCH_THREAD_SQL, (thread_id,))
        await cur.execute(GET_MESSAGES_SQL, (thread_id,))
        message_rows = await cur.fetchall()
    messages = [_decode_history_message(row) for row in message_rows]
    return ChatThreadHistory(
        thread_id=str(db_thread_id),
        title=title,
        created_at=created_at,
        last_active_at=last_active_at,
        message_count=int(message_count),
        messages=messages,
    )


async def resolve_threads(
    pool: AsyncConnectionPool,
    thread_ids: list[str],
    *,
    retention_days: float,
) -> list[ChatThreadSummary]:
    """Return summaries for known thread ids that still exist (no activity bump)."""
    if not thread_ids:
        return []
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(RESOLVE_THREADS_SQL, (thread_ids,))
        rows = await cur.fetchall()
    summaries: list[ChatThreadSummary] = []
    for db_thread_id, title, last_active_at, message_count in rows:
        if _is_expired(last_active_at, retention_days):
            continue
        summaries.append(
            ChatThreadSummary(
                thread_id=str(db_thread_id),
                title=title,
                last_active_at=last_active_at,
                message_count=int(message_count),
            )
        )
    return summaries


async def delete_expired_threads(
    pool: AsyncConnectionPool,
    retention_days: float,
) -> list[str]:
    """Delete threads idle past retention; messages cascade. Returns deleted ids."""
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(DELETE_EXPIRED_SQL, (retention_days,))
        rows = await cur.fetchall()
    return [str(row[0]) for row in rows]


class ChatCleanupScheduler:
    """Background loop deleting expired threads and their LangGraph checkpoints."""

    def __init__(
        self,
        pool: AsyncConnectionPool,
        *,
        retention_days: float,
        interval_seconds: float,
        checkpointer: Any | None = None,
    ) -> None:
        self._pool = pool
        self._retention_days = retention_days
        self._interval_seconds = interval_seconds
        self._checkpointer = checkpointer
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        """Return whether the cleanup background task is active."""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start the background cleanup loop (idempotent)."""
        if self.running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="chat-cleanup-scheduler")
        logger.info(
            "Chat cleanup scheduler started (retention_days=%.2f, interval_hours=%.2f)",
            self._retention_days,
            self._interval_seconds / 3600.0,
        )

    async def stop(self) -> None:
        """Stop the background cleanup loop cleanly on app shutdown."""
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        logger.info("Chat cleanup scheduler stopped")

    async def _run_cycle(self) -> float:
        deleted = await delete_expired_threads(self._pool, self._retention_days)
        if deleted:
            logger.info("Deleted %d expired chat thread(s)", len(deleted))
            for thread_id in deleted:
                await delete_thread_checkpoints(self._checkpointer, thread_id)
        return self._interval_seconds

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                wait_seconds = await self._run_cycle()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in chat cleanup scheduler cycle")
                wait_seconds = min(60.0, self._interval_seconds)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_seconds)
            except TimeoutError:
                continue


def build_chat_cleanup_scheduler(
    pool: AsyncConnectionPool,
    retention_days: float,
    interval_seconds: float,
    checkpointer: Any | None = None,
) -> ChatCleanupScheduler:
    """Create a configured ChatCleanupScheduler."""
    return ChatCleanupScheduler(
        pool,
        retention_days=retention_days,
        interval_seconds=interval_seconds,
        checkpointer=checkpointer,
    )

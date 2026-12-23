"""Unit tests for db/chat.py thread storage, history fetch, and expiry."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from psycopg import OperationalError
from psycopg import errors as psycopg_errors

from db.chat import (
    RESERVE_THREAD_SQL,
    SCHEMA_STATEMENTS,
    ChatCleanupScheduler,
    delete_expired_threads,
    delete_thread_checkpoints,
    derive_thread_title,
    ensure_chat_schema,
    get_thread_history,
    reserve_chat_thread,
    resolve_threads,
    save_chat_turn,
)
from schemas.chat import ChatRequest


class FakeCursor:
    """Minimal async cursor recording statements with scripted reads."""

    def __init__(
        self,
        fetchone_results: list[Any] | None = None,
        fetchall_results: list[Any] | None = None,
        execute_side_effects: list[Any] | None = None,
    ) -> None:
        self.executed: list[tuple[str, Any]] = []
        self._fetchone_results = list(fetchone_results or [])
        self._fetchall_results = list(fetchall_results or [])
        self._execute_side_effects = list(execute_side_effects or [])

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))
        if self._execute_side_effects:
            effect = self._execute_side_effects.pop(0)
            if isinstance(effect, Exception):
                raise effect

    async def fetchone(self) -> Any:
        if self._fetchone_results:
            return self._fetchone_results.pop(0)
        return None

    async def fetchall(self) -> Any:
        if self._fetchall_results:
            return self._fetchall_results.pop(0)
        return []


class FakeConnection:
    """Minimal async connection exposing transaction() and cursor()."""

    def __init__(self, cursor: FakeCursor) -> None:
        self.cursor_obj = cursor
        self.transactions = 0

    async def execute(self, sql: str, params: Any = None) -> None:
        await self.cursor_obj.execute(sql, params)

    @asynccontextmanager
    async def transaction(self):  # type: ignore[no-untyped-def]
        self.transactions += 1
        yield

    @asynccontextmanager
    async def cursor(self):  # type: ignore[no-untyped-def]
        yield self.cursor_obj


class FakePool:
    """Minimal async pool yielding a FakeConnection."""

    def __init__(self, cursor: FakeCursor | None = None) -> None:
        self.cursor = cursor or FakeCursor()
        self.conn = FakeConnection(self.cursor)

    @asynccontextmanager
    async def connection(self):  # type: ignore[no-untyped-def]
        yield self.conn


def _thread_id() -> str:
    return str(uuid4())


def test_derive_thread_title_truncates_and_uses_first_line() -> None:
    assert derive_thread_title("  Hello world  ") == "Hello world"
    assert derive_thread_title("First line\nSecond line") == "First line"
    assert derive_thread_title("   ") == "New chat"
    long_title = derive_thread_title("x" * 200)
    assert len(long_title) == 80
    assert long_title.endswith("…")


def test_chat_request_rejects_non_uuid_thread_id() -> None:
    with pytest.raises(ValueError, match="UUID v4"):
        ChatRequest(message="Hi", thread_id="thread-1")
    with pytest.raises(ValueError, match="UUID v4"):
        # Version 1 UUID is not accepted.
        ChatRequest(message="Hi", thread_id="6ec0bd7f-11c0-11e1-8c00-010203040506")


def test_chat_request_normalizes_uuid_thread_id() -> None:
    thread_id = _thread_id()
    assert ChatRequest(message="Hi", thread_id=f"  {thread_id.upper()}  ").thread_id == thread_id
    assert ChatRequest(message="Hi", thread_id="   ").thread_id is None
    assert ChatRequest(message="Hi").thread_id is None


def test_ensure_chat_schema_runs_all_ddl_statements_in_transaction() -> None:
    pool = FakePool()
    asyncio.run(ensure_chat_schema(pool))  # type: ignore[arg-type]

    assert pool.conn.transactions == 1
    assert [sql for sql, _ in pool.cursor.executed] == list(SCHEMA_STATEMENTS)


class FakeCheckpointer:
    """Minimal checkpointer recording deleted thread ids."""

    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def adelete_thread(self, thread_id: str) -> None:
        self.deleted.append(thread_id)


def test_save_chat_turn_upserts_thread_and_appends_two_messages() -> None:
    thread_id = _thread_id()
    pool = FakePool(FakeCursor(fetchone_results=[None, (4,)]))

    asyncio.run(
        save_chat_turn(
            pool,  # type: ignore[arg-type]
            thread_id=thread_id,
            user_message="What pays well?",
            assistant_message="Here is the breakdown.",
            retention_days=7.0,
            blocks=[{"type": "markdown", "content": "Here is the breakdown."}],
            next_prompts=["Follow up"],
            tools_used=["search_postings"],
        )
    )

    statements = [sql for sql, _ in pool.cursor.executed]
    assert len(statements) == 5
    assert "SELECT last_active_at" in statements[0]
    assert "INSERT INTO chat_threads" in statements[1]
    assert "MAX(seq)" in statements[2]
    assert "INSERT INTO chat_messages" in statements[3]
    assert "INSERT INTO chat_messages" in statements[4]
    user_params = pool.cursor.executed[3][1]
    assistant_params = pool.cursor.executed[4][1]
    assert user_params[1:4] == ("user", 5, "What pays well?")
    assert assistant_params[1:4] == ("assistant", 6, "Here is the breakdown.")
    assert "Follow up" in assistant_params[5]


def test_save_chat_turn_retries_seq_on_unique_conflict() -> None:
    thread_id = _thread_id()
    pool = FakePool(
        FakeCursor(
            fetchone_results=[None, (0,), (2,)],
            execute_side_effects=[
                None,
                None,
                None,
                psycopg_errors.UniqueViolation("duplicate seq"),
                None,
                None,
                None,
                None,
            ],
        )
    )

    asyncio.run(
        save_chat_turn(
            pool,  # type: ignore[arg-type]
            thread_id=thread_id,
            user_message="Hi",
            assistant_message="Hello",
            retention_days=7.0,
        )
    )

    # Expiry probe plus first attempt wrote 4 statements before conflicting;
    # retry wrote 4 more.
    assert len(pool.cursor.executed) == 8
    retry_user_params = pool.cursor.executed[6][1]
    assert retry_user_params[1:3] == ("user", 3)


def test_save_chat_turn_restarts_expired_thread_fresh() -> None:
    thread_id = _thread_id()
    stale = datetime.now(UTC) - timedelta(days=8)
    checkpointer = FakeCheckpointer()
    pool = FakePool(FakeCursor(fetchone_results=[(stale,), (0,)]))

    asyncio.run(
        save_chat_turn(
            pool,  # type: ignore[arg-type]
            thread_id=thread_id,
            user_message="Fresh start",
            assistant_message="Hello again",
            retention_days=7.0,
            checkpointer=checkpointer,
        )
    )

    statements = [sql for sql, _ in pool.cursor.executed]
    assert "DELETE FROM chat_threads" in statements[1]
    assert checkpointer.deleted == [thread_id]
    # After the wipe the turn starts back at seq 1 and 2.
    assert pool.cursor.executed[4][1][1:3] == ("user", 1)
    assert pool.cursor.executed[5][1][1:3] == ("assistant", 2)


def test_get_thread_history_returns_messages_and_bumps_activity() -> None:
    thread_id = _thread_id()
    now = datetime.now(UTC)
    pool = FakePool(
        FakeCursor(
            fetchone_results=[(now,), (thread_id, "What pays well?", now, now, 2)],
            fetchall_results=[
                [
                    (1, "user", "What pays well?", [], [], [], now),
                    (
                        2,
                        "assistant",
                        "Here is the breakdown.",
                        [{"type": "markdown", "content": "Here is the breakdown."}],
                        ["Follow up"],
                        ["search_postings"],
                        now,
                    ),
                ]
            ],
        )
    )

    history = asyncio.run(
        get_thread_history(pool, thread_id, retention_days=7.0)  # type: ignore[arg-type]
    )

    assert history is not None
    assert history.thread_id == thread_id
    assert history.title == "What pays well?"
    assert [message.seq for message in history.messages] == [1, 2]
    assert history.messages[1].next_prompts == ["Follow up"]
    assert history.messages[1].tools_used == ["search_postings"]
    statements = [sql for sql, _ in pool.cursor.executed]
    assert any("last_active_at = NOW()" in sql for sql in statements)


def test_get_thread_history_returns_none_when_missing() -> None:
    pool = FakePool(FakeCursor(fetchone_results=[None, None]))

    history = asyncio.run(
        get_thread_history(pool, _thread_id(), retention_days=7.0)  # type: ignore[arg-type]
    )

    assert history is None


def test_get_thread_history_deletes_expired_thread_without_resurrecting() -> None:
    thread_id = _thread_id()
    stale = datetime.now(UTC) - timedelta(days=8)
    checkpointer = FakeCheckpointer()
    pool = FakePool(FakeCursor(fetchone_results=[(stale,)]))

    history = asyncio.run(
        get_thread_history(  # type: ignore[arg-type]
            pool, thread_id, retention_days=7.0, checkpointer=checkpointer
        )
    )

    assert history is None
    statements = [sql for sql, _ in pool.cursor.executed]
    assert any("DELETE FROM chat_threads" in sql for sql in statements)
    assert not any("last_active_at = NOW()" in sql for sql in statements)
    assert checkpointer.deleted == [thread_id]


def test_delete_thread_checkpoints_tolerates_missing_and_failing() -> None:
    asyncio.run(delete_thread_checkpoints(None, _thread_id()))
    asyncio.run(delete_thread_checkpoints(object(), _thread_id()))

    class FailingCheckpointer:
        async def adelete_thread(self, thread_id: str) -> None:
            raise RuntimeError("saver down")

    # Best-effort cleanup never raises.
    asyncio.run(delete_thread_checkpoints(FailingCheckpointer(), _thread_id()))


def test_delete_thread_checkpoints_retries_transient_errors() -> None:
    attempts = 0

    class FlakyCheckpointer:
        async def adelete_thread(self, thread_id: str) -> None:
            nonlocal attempts
            _ = thread_id
            attempts += 1
            if attempts < 3:
                raise OperationalError("connection dropped")

    # Two transient blips, then success: all inside the retry budget.
    asyncio.run(delete_thread_checkpoints(FlakyCheckpointer(), _thread_id()))

    assert attempts == 3


def test_cleanup_scheduler_deletes_expired_and_stops_cleanly() -> None:
    deleted_id = _thread_id()
    pool = FakePool(FakeCursor(fetchall_results=[[(deleted_id,)]]))
    checkpointer = FakeCheckpointer()

    async def run() -> None:
        scheduler = ChatCleanupScheduler(
            pool,  # type: ignore[arg-type]
            retention_days=7.0,
            interval_seconds=3600.0,
            checkpointer=checkpointer,
        )
        scheduler.start()
        assert scheduler.running is True
        for _ in range(200):
            if checkpointer.deleted:
                break
            await asyncio.sleep(0.01)
        await scheduler.stop()
        assert scheduler.running is False

    asyncio.run(run())

    assert checkpointer.deleted == [deleted_id]
    sql, params = pool.cursor.executed[0]
    assert "DELETE FROM chat_threads" in sql
    assert params == (7.0,)


def test_resolve_threads_returns_found_and_skips_expired() -> None:
    fresh_id, stale_id = _thread_id(), _thread_id()
    now = datetime.now(UTC)
    stale = now - timedelta(days=9)
    pool = FakePool(
        FakeCursor(
            fetchall_results=[
                [
                    (fresh_id, "Fresh chat", now, 4),
                    (stale_id, "Stale chat", stale, 2),
                ]
            ]
        )
    )

    summaries = asyncio.run(
        resolve_threads(pool, [fresh_id, stale_id], retention_days=7.0)  # type: ignore[arg-type]
    )

    assert [summary.thread_id for summary in summaries] == [fresh_id]
    assert summaries[0].message_count == 4


def test_resolve_threads_returns_empty_without_querying() -> None:
    pool = FakePool()

    summaries = asyncio.run(resolve_threads(pool, [], retention_days=7.0))  # type: ignore[arg-type]

    assert summaries == []
    assert pool.cursor.executed == []


def test_reserve_chat_thread_inserts_zero_message_row() -> None:
    thread_id = _thread_id()
    pool = FakePool()

    asyncio.run(reserve_chat_thread(pool, thread_id, "Hello"))  # type: ignore[arg-type]

    assert len(pool.cursor.executed) == 1
    sql, params = pool.cursor.executed[0]
    assert sql == RESERVE_THREAD_SQL
    assert params == (thread_id, "Hello")
    assert "ON CONFLICT (thread_id) DO NOTHING" in sql


def test_resolve_threads_sql_excludes_zero_message_rows() -> None:
    pool = FakePool(FakeCursor(fetchall_results=[[]]))

    asyncio.run(resolve_threads(pool, [_thread_id()], retention_days=7.0))  # type: ignore[arg-type]

    sql, _params = pool.cursor.executed[0]
    assert "message_count > 0" in sql


def test_delete_expired_threads_returns_deleted_ids() -> None:
    deleted_id = _thread_id()
    pool = FakePool(FakeCursor(fetchall_results=[[(deleted_id,)]]))

    deleted = asyncio.run(delete_expired_threads(pool, 7.0))  # type: ignore[arg-type]

    assert deleted == [deleted_id]
    sql, params = pool.cursor.executed[0]
    assert "DELETE FROM chat_threads" in sql
    assert params == (7.0,)

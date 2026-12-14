"""Unit tests for db/jobs.py SQL helpers, parameter binding, and row decoding."""

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from data.normalize import compute_posting_fingerprint
from db.jobs import (
    FINISH_RUN_SQL,
    GET_SCHEDULE_SQL,
    SCHEMA_STATEMENTS,
    STALE_RUN_CLEANUP_SQL,
    STALE_SCHEDULE_CLEANUP_SQL,
    START_RUN_SQL,
    UPSERT_JOB_POSTING_SQL,
    UPSERT_SCHEDULE_CANCELLED_SQL,
    UPSERT_SCHEDULE_COMPLETE_SQL,
    UPSERT_SCHEDULE_FAILED_SQL,
    UPSERT_SCHEDULE_START_SQL,
    ensure_jobs_schema,
    finish_ingestion_run,
    get_ingestion_schedule,
    try_start_ingestion_run,
    upsert_job_postings,
)
from schemas.jobs import NormalizedJobPosting

_NAMED_PARAM_RE = re.compile(r"%\(([a-z_]+)\)s")


class FakeCursor:
    """Minimal async cursor recording executed statements and parameters."""

    def __init__(self, fetchone_results: list[Any] | None = None) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.executemany_calls: list[tuple[str, list[Any]]] = []
        self._fetchone_results = list(fetchone_results or [])

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))

    async def executemany(self, sql: str, params_seq: Any) -> None:
        self.executemany_calls.append((sql, list(params_seq)))

    async def fetchone(self) -> Any:
        if self._fetchone_results:
            return self._fetchone_results.pop(0)
        return None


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

    def __init__(self, fetchone_results: list[Any] | None = None) -> None:
        self.cursor = FakeCursor(fetchone_results=fetchone_results)
        self.conn = FakeConnection(self.cursor)

    @asynccontextmanager
    async def connection(self):  # type: ignore[no-untyped-def]
        yield self.conn


def _posting(external_id: str = "job-1", *, source_key: str = "arbeitnow_uk") -> NormalizedJobPosting:
    return NormalizedJobPosting(
        source="arbeitnow",
        source_key=source_key,
        external_id=external_id,
        fingerprint=compute_posting_fingerprint(
            company_name="Acme",
            title="Backend Engineer",
            location="London",
        ),
        title="Backend Engineer",
        company_name="Acme",
        description_text="Build APIs.",
        url=f"https://www.arbeitnow.co.uk/jobs/acme/{external_id}",
        location="London",
        country_code="GB",
        tags=["Backend"],
        posted_at=datetime(2026, 12, 14, 9, 0, tzinfo=UTC),
    )


def test_ensure_jobs_schema_runs_all_ddl_statements_in_transaction() -> None:
    pool = FakePool()
    asyncio.run(ensure_jobs_schema(pool))  # type: ignore[arg-type]

    assert pool.conn.transactions == 1
    assert [sql for sql, _ in pool.cursor.executed] == list(SCHEMA_STATEMENTS)


def test_upsert_job_postings_deduplicates_and_matches_all_sql_params() -> None:
    pool = FakePool()
    p1 = _posting("slug-1", source_key="arbeitnow_uk")
    p2 = _posting("slug-2", source_key="ashby:acme")

    written = asyncio.run(upsert_job_postings(pool, [p1, p2]))  # type: ignore[arg-type]

    assert written == 1
    assert len(pool.cursor.executemany_calls) == 1
    sql, params_list = pool.cursor.executemany_calls[0]
    assert sql == UPSERT_JOB_POSTING_SQL
    assert len(params_list) == 1

    params = params_list[0]
    expected_keys = set(_NAMED_PARAM_RE.findall(UPSERT_JOB_POSTING_SQL))
    assert set(params.keys()) == expected_keys

    source_refs = json.loads(params["source_refs"])
    assert set(source_refs.keys()) == {"arbeitnow_uk", "ashby:acme"}
    assert json.loads(params["raw_metadata"]) == {}


def test_try_start_ingestion_run_claims_lease_or_returns_none_when_busy() -> None:
    claimed_pool = FakePool(fetchone_results=[(99,)])
    run_id = asyncio.run(
        try_start_ingestion_run(
            claimed_pool,  # type: ignore[arg-type]
            source="arbeitnow",
            source_key="arbeitnow_uk",
            stale_after_seconds=3600,
        )
    )
    assert run_id == 99
    assert [sql for sql, _ in claimed_pool.cursor.executed] == [
        STALE_RUN_CLEANUP_SQL,
        STALE_SCHEDULE_CLEANUP_SQL,
        START_RUN_SQL,
        UPSERT_SCHEDULE_START_SQL,
    ]
    assert claimed_pool.cursor.executed[-1][1] == ("arbeitnow_uk", "arbeitnow", 99)

    busy_pool = FakePool(fetchone_results=[None])
    busy_result = asyncio.run(
        try_start_ingestion_run(
            busy_pool,  # type: ignore[arg-type]
            source="arbeitnow",
            source_key="arbeitnow_uk",
        )
    )
    assert busy_result is None
    assert [sql for sql, _ in busy_pool.cursor.executed] == [
        STALE_RUN_CLEANUP_SQL,
        STALE_SCHEDULE_CLEANUP_SQL,
        START_RUN_SQL,
    ]


def test_finish_ingestion_run_completed_failed_and_cancelled_paths() -> None:
    now = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    next_run = now + timedelta(hours=24)

    # Completed run advances newest_posted_at on ingestion_schedule.
    done_pool = FakePool()
    asyncio.run(
        finish_ingestion_run(
            done_pool,  # type: ignore[arg-type]
            run_id=1,
            source="arbeitnow",
            source_key="arbeitnow_uk",
            status="completed",
            pages_fetched=2,
            jobs_fetched=150,
            jobs_upserted=140,
            next_run_at=next_run,
            newest_posted_at=now,
        )
    )
    assert [sql for sql, _ in done_pool.cursor.executed] == [
        FINISH_RUN_SQL,
        UPSERT_SCHEDULE_COMPLETE_SQL,
    ]
    assert done_pool.cursor.executed[1][1] == ("arbeitnow_uk", "arbeitnow", next_run, now, 1)

    # Failed run does NOT touch newest_posted_at on ingestion_schedule.
    failed_pool = FakePool()
    asyncio.run(
        finish_ingestion_run(
            failed_pool,  # type: ignore[arg-type]
            run_id=2,
            source="arbeitnow",
            source_key="arbeitnow_uk",
            status="failed",
            pages_fetched=1,
            jobs_fetched=100,
            jobs_upserted=95,
            next_run_at=now + timedelta(minutes=15),
            newest_posted_at=now,
            error_message="HTTP 503",
        )
    )
    assert [sql for sql, _ in failed_pool.cursor.executed] == [
        FINISH_RUN_SQL,
        UPSERT_SCHEDULE_FAILED_SQL,
    ]
    assert "newest_posted_at" not in UPSERT_SCHEDULE_FAILED_SQL
    assert failed_pool.cursor.executed[1][1] == (
        "arbeitnow_uk",
        "arbeitnow",
        now + timedelta(minutes=15),
        2,
        "HTTP 503",
    )

    # Clean shutdown cancellation does not increment consecutive_failures.
    cancelled_pool = FakePool()
    asyncio.run(
        finish_ingestion_run(
            cancelled_pool,  # type: ignore[arg-type]
            run_id=3,
            source="arbeitnow",
            source_key="arbeitnow_uk",
            status="failed",
            pages_fetched=1,
            jobs_fetched=50,
            jobs_upserted=50,
            next_run_at=now,
            newest_posted_at=now,
            error_message="Ingestion cancelled during shutdown.",
            count_as_failure=False,
        )
    )
    assert [sql for sql, _ in cancelled_pool.cursor.executed] == [
        FINISH_RUN_SQL,
        UPSERT_SCHEDULE_CANCELLED_SQL,
    ]
    assert "consecutive_failures + 1" not in UPSERT_SCHEDULE_CANCELLED_SQL
    assert "newest_posted_at" not in UPSERT_SCHEDULE_CANCELLED_SQL


def test_get_ingestion_schedule_decodes_row_and_handles_missing() -> None:
    empty_pool = FakePool(fetchone_results=[None])
    assert asyncio.run(get_ingestion_schedule(empty_pool, "arbeitnow_uk")) is None  # type: ignore[arg-type]

    ts = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    row = (
        "arbeitnow_uk",
        "arbeitnow",
        "idle",
        ts - timedelta(minutes=2),
        ts,
        ts,
        ts + timedelta(hours=24),
        ts - timedelta(minutes=5),
        0,
        12,
        None,
        ts,
    )
    pool = FakePool(fetchone_results=[row])
    state = asyncio.run(get_ingestion_schedule(pool, "arbeitnow_uk"))  # type: ignore[arg-type]

    assert pool.cursor.executed == [(GET_SCHEDULE_SQL, ("arbeitnow_uk",))]
    assert state is not None
    assert state.source_key == "arbeitnow_uk"
    assert state.source == "arbeitnow"
    assert state.status == "idle"
    assert state.next_run_at == ts + timedelta(hours=24)
    assert state.newest_posted_at == ts - timedelta(minutes=5)
    assert state.consecutive_failures == 0
    assert state.last_run_id == 12

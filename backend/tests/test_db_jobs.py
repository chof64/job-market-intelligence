"""Unit tests for db/jobs.py SQL helpers, parameter binding, and row decoding."""

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from data.normalize import compute_posting_fingerprint
from db.jobs import (
    FINISH_RUN_SQL,
    GET_SCHEDULE_SQL,
    SCHEMA_STATEMENTS,
    STALE_RUN_CLEANUP_SQL,
    START_RUN_SQL,
    UPSERT_JOB_POSTING_SQL,
    UPSERT_SCHEDULE_CANCELLED_SQL,
    UPSERT_SCHEDULE_COMPLETE_SQL,
    UPSERT_SCHEDULE_FAILED_SQL,
    UPSERT_SCHEDULE_START_SQL,
    ensure_jobs_schema,
    ensure_trgm_search_indexes,
    finish_ingestion_run,
    get_ingestion_schedule,
    try_start_ingestion_run,
    upsert_job_postings,
)
from db.pool import create_pool
from schemas.jobs import NormalizedJobPosting, SourceRef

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


def _posting(
    external_id: str = "job-1", *, source_key: str = "arbeitnow_uk"
) -> NormalizedJobPosting:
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


def test_ensure_trgm_search_indexes_creates_extension_and_indexes() -> None:
    pool = FakePool(fetchone_results=[(1,)])
    asyncio.run(ensure_trgm_search_indexes(pool))  # type: ignore[arg-type]

    statements = [sql for sql, _ in pool.cursor.executed]
    assert statements[0] == "CREATE EXTENSION IF NOT EXISTS pg_trgm"
    assert "FROM pg_extension" in statements[1]
    assert "idx_job_postings_city_trgm" in statements[2]
    assert "idx_job_postings_location_trgm" in statements[3]
    assert "idx_job_postings_company_trgm" in statements[4]
    assert all("gin_trgm_ops" in sql for sql in statements[2:])


def test_ensure_trgm_search_indexes_skips_when_extension_missing() -> None:
    pool = FakePool(fetchone_results=[None])
    asyncio.run(ensure_trgm_search_indexes(pool))  # type: ignore[arg-type]

    statements = [sql for sql, _ in pool.cursor.executed]
    assert len(statements) == 2
    assert all("CREATE INDEX" not in sql for sql in statements)


def test_ensure_trgm_search_indexes_skips_when_install_fails() -> None:
    pool = FakePool()
    original_execute = pool.cursor.execute

    async def failing_execute(sql: str, params: Any = None) -> None:
        if "CREATE EXTENSION" in sql:
            raise RuntimeError("permission denied to create extension")
        await original_execute(sql, params)

    pool.cursor.execute = failing_execute  # type: ignore[method-assign]
    asyncio.run(ensure_trgm_search_indexes(pool))  # type: ignore[arg-type]

    assert pool.cursor.executed == []


def test_upsert_job_postings_sends_all_rows_and_matches_all_sql_params() -> None:
    pool = FakePool()
    p1 = _posting("slug-1", source_key="arbeitnow_uk")
    p2 = _posting("slug-2", source_key="ashby:acme")

    written = asyncio.run(upsert_job_postings(pool, [p1, p2]))  # type: ignore[arg-type]

    # Same fingerprint across both postings => 1 unique fingerprint, 2 SQL upserts.
    assert written == 1
    assert len(pool.cursor.executemany_calls) == 1
    sql, params_list = pool.cursor.executemany_calls[0]
    assert sql == UPSERT_JOB_POSTING_SQL
    assert len(params_list) == 2

    expected_keys = set(_NAMED_PARAM_RE.findall(UPSERT_JOB_POSTING_SQL))
    for params in params_list:
        assert set(params.keys()) == expected_keys
        assert json.loads(params["raw_metadata"]) == {}

    assert set(json.loads(params_list[0]["source_refs"]).keys()) == {"arbeitnow_uk"}
    assert set(json.loads(params_list[1]["source_refs"]).keys()) == {"ashby:acme"}
    # Conflict updates with richer content/salary/tags/new-source skills reset enrichment_version.
    assert "enrichment_version = CASE" in UPSERT_JOB_POSTING_SQL
    assert "NOT (job_postings.source_refs ? EXCLUDED.source_key)" in UPSERT_JOB_POSTING_SQL
    assert "job_postings.skills @> EXCLUDED.skills" not in UPSERT_JOB_POSTING_SQL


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
        START_RUN_SQL,
        UPSERT_SCHEDULE_START_SQL,
    ]
    assert "next_run_at = LEAST(ingestion_schedule.next_run_at, NOW())" in UPSERT_SCHEDULE_START_SQL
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


@pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="needs TEST_DATABASE_URL pointing to Postgres",
)
def test_jobs_sql_integration_round_trip() -> None:
    """Exercise DDL, lease locking, cross-source upsert merge, and schedule SQL on Postgres."""
    database_url = os.environ["TEST_DATABASE_URL"]
    token = uuid4().hex[:10]
    source_key = f"test_source_{token}"
    fp = compute_posting_fingerprint(
        company_name=f"Alan {token}",
        title="Senior Backend Engineer",
        location="London",
    )
    earlier = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    later = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    from_arbeitnow = NormalizedJobPosting(
        source="arbeitnow",
        source_key=source_key,
        external_id=f"slug-{token}",
        fingerprint=fp,
        title="Senior Backend Engineer",
        company_name=f"Alan {token}",
        description_text="Short summary.",
        url=f"https://www.arbeitnow.co.uk/jobs/alan/{token}",
        location="London",
        country_code="GB",
        work_mode="unknown",
        employment_type="unknown",
        seniority="senior",
        tags=["Backend"],
        posted_at=later,
        source_refs={
            source_key: SourceRef(
                source="arbeitnow",
                source_key=source_key,
                external_id=f"slug-{token}",
                url=f"https://www.arbeitnow.co.uk/jobs/alan/{token}",
                attribution_url="https://www.arbeitnow.co.uk",
            )
        },
    )
    from_ashby = NormalizedJobPosting(
        source="ashby",
        source_key=f"ashby:{token}",
        external_id=f"ashby-{token}",
        fingerprint=fp,
        title="Senior Backend Engineer",
        company_name=f"Alan {token}",
        description_text="Detailed role description with responsibilities and benefits.",
        url=f"https://jobs.ashbyhq.com/alan/{token}",
        apply_url=f"https://jobs.ashbyhq.com/alan/{token}/apply",
        location="London",
        city="London",
        country_code="GB",
        work_mode="hybrid",
        employment_type="full_time",
        seniority="unknown",
        department="Engineering",
        tags=["Engineering"],
        salary_min=95000.0,
        salary_max=115000.0,
        salary_currency="GBP",
        salary_period="annual",
        posted_at=earlier,
    )
    conflicting_salary = from_ashby.model_copy(
        update={
            "source_key": f"greenhouse:{token}",
            "salary_min": 120000.0,
            "salary_max": None,
            "salary_currency": "USD",
            "salary_period": "annual",
        }
    )

    async def run() -> None:
        pool = create_pool(database_url, min_size=1, max_size=2)
        await pool.open()
        try:
            await ensure_jobs_schema(pool)

            run_id = await try_start_ingestion_run(pool, source="arbeitnow", source_key=source_key)
            assert run_id is not None
            assert (
                await try_start_ingestion_run(pool, source="arbeitnow", source_key=source_key)
                is None
            )

            written = await upsert_job_postings(
                pool, [from_arbeitnow, from_ashby, conflicting_salary]
            )
            assert written == 1

            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT description_text, apply_url, city, department, work_mode,
                           employment_type, seniority, tags, salary_min, salary_max,
                           salary_currency, salary_period, posted_at, source_refs
                    FROM job_postings
                    WHERE fingerprint = %s
                    """,
                    (fp,),
                )
                row = await cur.fetchone()
            assert row is not None
            assert row[0] == from_ashby.description_text
            assert row[1] == from_ashby.apply_url
            assert row[2] == "London"
            assert row[3] == "Engineering"
            assert row[4] == "hybrid"
            assert row[5] == "full_time"
            assert row[6] == "senior"
            assert row[7] == ["Backend", "Engineering"]
            assert float(row[8]) == 95000.0
            assert float(row[9]) == 115000.0
            assert row[10] == "GBP"
            assert row[11] == "annual"
            assert row[12] == earlier
            assert set(row[13].keys()) == {source_key, f"ashby:{token}"}

            next_run = datetime.now(tz=UTC) + timedelta(hours=24)
            await finish_ingestion_run(
                pool,
                run_id=run_id,
                source="arbeitnow",
                source_key=source_key,
                status="completed",
                pages_fetched=1,
                jobs_fetched=3,
                jobs_upserted=1,
                next_run_at=next_run,
                newest_posted_at=later,
            )
            state = await get_ingestion_schedule(pool, source_key)
            assert state is not None
            assert state.status == "idle"
            assert state.newest_posted_at == later
            assert state.consecutive_failures == 0
        finally:
            async with pool.connection() as conn, conn.transaction():
                await conn.execute("DELETE FROM job_postings WHERE fingerprint = %s", (fp,))
                await conn.execute(
                    "DELETE FROM ingestion_schedule WHERE source_key = %s", (source_key,)
                )
                await conn.execute(
                    "DELETE FROM ingestion_runs WHERE source_key = %s", (source_key,)
                )
            await pool.close()

    asyncio.run(run())

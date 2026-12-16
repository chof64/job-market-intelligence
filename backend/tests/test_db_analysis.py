"""Unit tests for db/analysis.py SQL helpers, parameter binding, and row decoding."""

import asyncio
import os
import re
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from data.enrich.pipeline import CURRENT_ENRICHMENT_VERSION, enrich_posting
from data.normalize import compute_posting_fingerprint
from db.analysis import (
    ANALYSIS_SCHEMA_STATEMENTS,
    APPLY_POSTING_ENRICHMENT_SQL,
    FETCH_ENRICHMENT_BATCH_SQL,
    FINISH_ANALYSIS_RUN_SQL,
    GET_ANALYSIS_SCHEDULE_SQL,
    GET_FX_RATES_SQL,
    STALE_ANALYSIS_RUN_CLEANUP_SQL,
    START_ANALYSIS_RUN_SQL,
    UPSERT_ANALYSIS_SCHEDULE_CANCELLED_SQL,
    UPSERT_ANALYSIS_SCHEDULE_COMPLETE_SQL,
    UPSERT_ANALYSIS_SCHEDULE_FAILED_SQL,
    UPSERT_ANALYSIS_SCHEDULE_START_SQL,
    UPSERT_FX_RATE_SQL,
    apply_posting_enrichments,
    ensure_analysis_schema,
    fetch_postings_for_enrichment,
    finish_analysis_run,
    get_analysis_schedule,
    get_fx_rates,
    try_start_analysis_run,
    upsert_fx_rates,
)
from db.jobs import ensure_jobs_schema, upsert_job_postings
from db.pool import create_pool
from schemas.analysis import FxRate, PostingEnrichmentUpdate
from schemas.jobs import NormalizedJobPosting

_NAMED_PARAM_RE = re.compile(r"%\(([a-z_]+)\)s")


class FakeCursor:
    """Minimal async cursor recording executed SQL statements and returning queued rows."""

    def __init__(
        self,
        *,
        fetchone_results: list[Any] | None = None,
        fetchall_results: list[list[Any]] | None = None,
    ) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.executemany_calls: list[tuple[str, list[Any]]] = []
        self._fetchone_results = list(fetchone_results or [])
        self._fetchall_results = list(fetchall_results or [])

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))

    async def executemany(self, sql: str, params_seq: Any) -> None:
        self.executemany_calls.append((sql, list(params_seq)))

    async def fetchone(self) -> Any:
        if self._fetchone_results:
            return self._fetchone_results.pop(0)
        return None

    async def fetchall(self) -> list[Any]:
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

    def __init__(
        self,
        *,
        fetchone_results: list[Any] | None = None,
        fetchall_results: list[list[Any]] | None = None,
    ) -> None:
        self.cursor = FakeCursor(
            fetchone_results=fetchone_results,
            fetchall_results=fetchall_results,
        )
        self.conn = FakeConnection(self.cursor)

    @asynccontextmanager
    async def connection(self):  # type: ignore[no-untyped-def]
        yield self.conn


def test_ensure_analysis_schema_runs_all_ddl_in_transaction() -> None:
    pool = FakePool()
    asyncio.run(ensure_analysis_schema(pool))  # type: ignore[arg-type]

    assert pool.conn.transactions == 1
    assert [sql for sql, _ in pool.cursor.executed] == list(ANALYSIS_SCHEMA_STATEMENTS)


def test_apply_posting_enrichments_matches_all_named_sql_params() -> None:
    pool = FakePool()
    update = PostingEnrichmentUpdate(
        posting_id=101,
        skills=["FastAPI", "PostgreSQL", "Python"],
        role_family="backend_engineering",
        city="London",
        country_code="GB",
        work_mode="hybrid",
        seniority="senior",
        min_years_experience=5,
        salary_min=70000.0,
        salary_max=90000.0,
        salary_currency="GBP",
        salary_period="annual",
        salary_source="extracted",
        salary_annual_usd_min=88900.0,
        salary_annual_usd_max=114300.0,
        salary_annual_usd_mid=101600.0,
        enrichment_version=CURRENT_ENRICHMENT_VERSION,
    )

    updated = asyncio.run(apply_posting_enrichments(pool, [update]))  # type: ignore[arg-type]
    assert updated == 1
    assert len(pool.cursor.executemany_calls) == 1
    sql, params_list = pool.cursor.executemany_calls[0]
    assert sql == APPLY_POSTING_ENRICHMENT_SQL
    expected_keys = set(_NAMED_PARAM_RE.findall(APPLY_POSTING_ENRICHMENT_SQL))
    assert set(params_list[0].keys()) == expected_keys
    # Guard against concurrent structured salary overwrites (bounds, currency, period).
    assert "IS NOT DISTINCT FROM %(salary_min)s" in APPLY_POSTING_ENRICHMENT_SQL
    assert "IS NOT DISTINCT FROM %(salary_currency)s" in APPLY_POSTING_ENRICHMENT_SQL
    assert "IS NOT DISTINCT FROM %(salary_period)s" in APPLY_POSTING_ENRICHMENT_SQL


def test_enrichment_queue_retries_unconverted_pay_only_on_fresh_fx() -> None:
    """Guard the fix: hopeless pay rows must not match the queue every cycle."""
    assert "salary_currency IS NOT NULL" in FETCH_ENRICHMENT_BATCH_SQL
    assert "salary_period IS NOT NULL" in FETCH_ENRICHMENT_BATCH_SQL
    assert "SELECT MAX(fetched_at) FROM fx_rates" in FETCH_ENRICHMENT_BATCH_SQL
    assert any("idx_job_postings_fx_retry" in stmt for stmt in ANALYSIS_SCHEMA_STATEMENTS)


def test_fetch_postings_for_enrichment_decodes_rows() -> None:
    row = (
        42,
        "Senior Python Engineer",
        "Acme",
        "Build APIs with FastAPI and Postgres. £70k - £90k.",
        "London, UK",
        None,
        "GB",
        "unknown",
        "full_time",
        "senior",
        ["Python"],
        [],
        None,
        None,
        None,
        None,
        None,
    )
    pool = FakePool(fetchall_results=[[row]])
    postings = asyncio.run(
        fetch_postings_for_enrichment(
            pool,  # type: ignore[arg-type]
            target_version=1,
            after_id=10,
            limit=50,
        )
    )
    assert pool.cursor.executed == [(FETCH_ENRICHMENT_BATCH_SQL, (10, 1, 50))]
    assert len(postings) == 1
    assert postings[0].id == 42
    assert postings[0].title == "Senior Python Engineer"
    assert postings[0].tags == ["Python"]


def test_fx_rate_upsert_and_decode() -> None:
    ts = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)
    pool = FakePool(
        fetchall_results=[
            [("GBP", 1.27, "frankfurter", date(2026, 12, 14), ts)],
        ]
    )
    written = asyncio.run(
        upsert_fx_rates(
            pool,  # type: ignore[arg-type]
            [
                FxRate(
                    currency_code="GBP",
                    rate_to_usd=1.27,
                    source="frankfurter",
                    as_of_date=date(2026, 12, 14),
                )
            ],
        )
    )
    assert written == 1
    assert pool.cursor.executemany_calls[0][0] == UPSERT_FX_RATE_SQL

    rates = asyncio.run(get_fx_rates(pool))  # type: ignore[arg-type]
    assert pool.cursor.executed[-1] == (GET_FX_RATES_SQL, None)
    assert rates["GBP"].rate_to_usd == 1.27
    assert rates["GBP"].fetched_at == ts


def test_analysis_run_lease_and_schedule_transitions() -> None:
    now = datetime(2026, 12, 15, 2, 0, tzinfo=UTC)
    next_run = now + timedelta(hours=1)

    claimed = FakePool(fetchone_results=[(77,)])
    run_id = asyncio.run(
        try_start_analysis_run(claimed, job_key="enrich_postings", stale_after_seconds=3600)  # type: ignore[arg-type]
    )
    assert run_id == 77
    assert [sql for sql, _ in claimed.cursor.executed] == [
        STALE_ANALYSIS_RUN_CLEANUP_SQL,
        START_ANALYSIS_RUN_SQL,
        UPSERT_ANALYSIS_SCHEDULE_START_SQL,
    ]

    busy = FakePool(fetchone_results=[None])
    assert (
        asyncio.run(try_start_analysis_run(busy, job_key="enrich_postings"))  # type: ignore[arg-type]
        is None
    )

    done_pool = FakePool()
    asyncio.run(
        finish_analysis_run(
            done_pool,  # type: ignore[arg-type]
            run_id=77,
            job_key="enrich_postings",
            status="completed",
            rows_scanned=100,
            rows_updated=100,
            batches_processed=1,
            next_run_at=next_run,
        )
    )
    assert [sql for sql, _ in done_pool.cursor.executed] == [
        FINISH_ANALYSIS_RUN_SQL,
        UPSERT_ANALYSIS_SCHEDULE_COMPLETE_SQL,
    ]

    fail_pool = FakePool()
    asyncio.run(
        finish_analysis_run(
            fail_pool,  # type: ignore[arg-type]
            run_id=78,
            job_key="enrich_postings",
            status="failed",
            rows_scanned=10,
            rows_updated=0,
            batches_processed=0,
            next_run_at=next_run,
            error_message="boom",
        )
    )
    assert [sql for sql, _ in fail_pool.cursor.executed] == [
        FINISH_ANALYSIS_RUN_SQL,
        UPSERT_ANALYSIS_SCHEDULE_FAILED_SQL,
    ]

    cancel_pool = FakePool()
    asyncio.run(
        finish_analysis_run(
            cancel_pool,  # type: ignore[arg-type]
            run_id=79,
            job_key="enrich_postings",
            status="failed",
            rows_scanned=0,
            rows_updated=0,
            batches_processed=0,
            next_run_at=now,
            error_message="cancelled",
            count_as_failure=False,
        )
    )
    assert [sql for sql, _ in cancel_pool.cursor.executed] == [
        FINISH_ANALYSIS_RUN_SQL,
        UPSERT_ANALYSIS_SCHEDULE_CANCELLED_SQL,
    ]

    schedule_pool = FakePool(
        fetchone_results=[("enrich_postings", "idle", now, now, now, next_run, 0, 77, None, now)]
    )
    state = asyncio.run(get_analysis_schedule(schedule_pool, "enrich_postings"))  # type: ignore[arg-type]
    assert schedule_pool.cursor.executed == [(GET_ANALYSIS_SCHEDULE_SQL, ("enrich_postings",))]
    assert state is not None
    assert state.job_key == "enrich_postings"
    assert state.last_run_id == 77


@pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="needs TEST_DATABASE_URL pointing to Postgres",
)
def test_analysis_sql_integration_round_trip() -> None:
    """Exercise analysis DDL, enrichment batch fetch/update, FX table, and lease SQL on Postgres."""
    database_url = os.environ["TEST_DATABASE_URL"]
    token = uuid4().hex[:10]
    job_key = f"test_enrich_{token}"
    fp = compute_posting_fingerprint(
        company_name=f"Acme {token}",
        title="Senior Backend Engineer",
        location="London, United Kingdom",
    )
    posting = NormalizedJobPosting(
        source="arbeitnow",
        source_key=f"test_{token}",
        external_id=f"slug-{token}",
        fingerprint=fp,
        title="Senior Backend Engineer",
        company_name=f"Acme {token}",
        description_text=(
            "We are hiring a Senior Backend Engineer with 5+ years of experience in "
            "Python, FastAPI, PostgreSQL, and Kubernetes. Hybrid 2 days per week in the office. "
            "Salary: £80,000 - £100,000 per annum."
        ),
        url=f"https://www.arbeitnow.co.uk/jobs/acme/{token}",
        location="London, United Kingdom",
        country_code="GB",
        tags=["Python", "Postgres"],
    )

    async def run() -> None:
        pool = create_pool(database_url, min_size=1, max_size=2)
        await pool.open()
        try:
            await ensure_jobs_schema(pool)
            await ensure_analysis_schema(pool)
            await upsert_job_postings(pool, [posting])

            batch = await fetch_postings_for_enrichment(
                pool, target_version=CURRENT_ENRICHMENT_VERSION, limit=200
            )
            target = next(p for p in batch if p.company_name == posting.company_name)
            update = enrich_posting(target, fx_rates={"USD": 1.0, "GBP": 1.25})
            await apply_posting_enrichments(pool, [update])

            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT skills, role_family, city, work_mode, min_years_experience,
                           salary_source, salary_annual_usd_mid, enrichment_version
                    FROM job_postings
                    WHERE fingerprint = %s
                    """,
                    (fp,),
                )
                row = await cur.fetchone()
            assert row is not None
            assert {"FastAPI", "Kubernetes", "PostgreSQL", "Python"}.issubset(set(row[0]))
            assert row[1] == "backend_engineering"
            assert row[2] == "London"
            assert row[3] == "hybrid"
            assert row[4] == 5
            assert row[5] == "extracted"
            assert float(row[6]) == 112500.0
            assert row[7] == CURRENT_ENRICHMENT_VERSION

            run_id = await try_start_analysis_run(pool, job_key=job_key)
            assert run_id is not None
            assert await try_start_analysis_run(pool, job_key=job_key) is None
            await finish_analysis_run(
                pool,
                run_id=run_id,
                job_key=job_key,
                status="completed",
                rows_scanned=1,
                rows_updated=1,
                batches_processed=1,
                next_run_at=datetime.now(tz=UTC) + timedelta(hours=1),
            )
            schedule = await get_analysis_schedule(pool, job_key)
            assert schedule is not None
            assert schedule.status == "idle"
        finally:
            async with pool.connection() as conn, conn.transaction():
                await conn.execute("DELETE FROM job_postings WHERE fingerprint = %s", (fp,))
                await conn.execute("DELETE FROM analysis_schedule WHERE job_key = %s", (job_key,))
                await conn.execute("DELETE FROM analysis_runs WHERE job_key = %s", (job_key,))
            await pool.close()

    asyncio.run(run())

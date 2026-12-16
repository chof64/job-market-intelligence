"""PostgreSQL schema bootstrap and storage operations for enrichment and analysis."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from psycopg_pool import AsyncConnectionPool

from schemas.analysis import (
    AnalysisRunStatus,
    AnalysisScheduleState,
    FxRate,
    JobPostingForEnrichment,
    PostingEnrichmentUpdate,
)

# Idempotent DDL statements run at app startup right after ensure_jobs_schema().
# Kept as separate statements so each runs cleanly under PgBouncer transaction pooling.
ANALYSIS_SCHEMA_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS role_family TEXT",
    "ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS min_years_experience SMALLINT",
    "ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS salary_source TEXT",
    "ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS salary_annual_usd_min NUMERIC(12, 2)",
    "ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS salary_annual_usd_max NUMERIC(12, 2)",
    "ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS salary_annual_usd_mid NUMERIC(12, 2)",
    "ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS enrichment_version SMALLINT NOT NULL DEFAULT 0",
    "ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS enriched_at TIMESTAMPTZ",
    "ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS expired_at TIMESTAMPTZ",
    """
    CREATE INDEX IF NOT EXISTS idx_job_postings_enrichment_queue
        ON job_postings (enrichment_version, id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_job_postings_fx_retry
        ON job_postings (id)
        WHERE salary_annual_usd_mid IS NULL
          AND (salary_min IS NOT NULL OR salary_max IS NOT NULL)
          AND salary_currency IS NOT NULL
          AND salary_period IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_job_postings_role_family_active
        ON job_postings (role_family)
        WHERE is_active
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_job_postings_salary_usd_active
        ON job_postings (salary_annual_usd_mid)
        WHERE is_active AND salary_annual_usd_mid IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS fx_rates (
        currency_code TEXT PRIMARY KEY,
        rate_to_usd NUMERIC(14, 6) NOT NULL,
        source TEXT NOT NULL,
        as_of_date DATE NOT NULL,
        fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS analysis_runs (
        id BIGSERIAL PRIMARY KEY,
        job_key TEXT NOT NULL,
        started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        finished_at TIMESTAMPTZ,
        status TEXT NOT NULL,
        rows_scanned INTEGER NOT NULL DEFAULT 0,
        rows_updated INTEGER NOT NULL DEFAULT 0,
        batches_processed INTEGER NOT NULL DEFAULT 0,
        error_message TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_analysis_runs_active_job
        ON analysis_runs (job_key)
        WHERE status = 'running'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_analysis_runs_job_finished
        ON analysis_runs (job_key, finished_at DESC NULLS LAST)
    """,
    """
    CREATE TABLE IF NOT EXISTS analysis_schedule (
        job_key TEXT PRIMARY KEY,
        status TEXT NOT NULL DEFAULT 'idle',
        last_started_at TIMESTAMPTZ,
        last_finished_at TIMESTAMPTZ,
        last_success_at TIMESTAMPTZ,
        next_run_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        last_run_id BIGINT REFERENCES analysis_runs(id) ON DELETE SET NULL,
        last_error TEXT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_analysis_schedule_next_run
        ON analysis_schedule (next_run_at ASC)
    """,
)

UPSERT_FX_RATE_SQL = """
INSERT INTO fx_rates (
    currency_code,
    rate_to_usd,
    source,
    as_of_date,
    fetched_at
) VALUES (
    %(currency_code)s,
    %(rate_to_usd)s,
    %(source)s,
    %(as_of_date)s,
    NOW()
)
ON CONFLICT (currency_code) DO UPDATE SET
    rate_to_usd = EXCLUDED.rate_to_usd,
    source = EXCLUDED.source,
    as_of_date = EXCLUDED.as_of_date,
    fetched_at = NOW()
"""

GET_FX_RATES_SQL = """
SELECT currency_code, rate_to_usd, source, as_of_date, fetched_at
FROM fx_rates
ORDER BY currency_code ASC
"""

FETCH_ENRICHMENT_BATCH_SQL = """
SELECT
    id,
    title,
    company_name,
    description_text,
    location,
    city,
    country_code,
    work_mode,
    employment_type,
    seniority,
    tags,
    skills,
    salary_min,
    salary_max,
    salary_currency,
    salary_period,
    salary_source
FROM job_postings
WHERE id > %s
  AND (
      enrichment_version < %s
      -- Retry pay that previously failed dollar conversion only when fresh
      -- exchange rates arrived after the last try (and the row names a money
      -- type and period, without which no rate can ever fix it). Backed by
      -- idx_job_postings_fx_retry so empty hourly polls stay index-only.
      OR (
          salary_annual_usd_mid IS NULL
          AND (salary_min IS NOT NULL OR salary_max IS NOT NULL)
          AND salary_currency IS NOT NULL
          AND salary_period IS NOT NULL
          AND (enriched_at IS NULL OR enriched_at < (SELECT MAX(fetched_at) FROM fx_rates))
      )
  )
ORDER BY id ASC
LIMIT %s
"""

# Applies deterministic enrichment outputs while preserving source-verified fields:
# - Structured source salaries are never overwritten by extracted salaries.
# - Known work_mode/seniority/city/country_code values are preserved over fallbacks.
# - Canonical extracted skills replace only the normalized list (which already folds
#   in any source-provided tags/skills).
APPLY_POSTING_ENRICHMENT_SQL = """
UPDATE job_postings
SET skills = %(skills)s,
    role_family = %(role_family)s,
    city = COALESCE(NULLIF(job_postings.city, ''), %(city)s),
    country_code = COALESCE(NULLIF(job_postings.country_code, ''), %(country_code)s),
    work_mode = CASE
        WHEN job_postings.work_mode = 'unknown' AND %(work_mode)s <> 'unknown'
        THEN %(work_mode)s
        ELSE job_postings.work_mode
    END,
    seniority = CASE
        WHEN job_postings.seniority = 'unknown' AND %(seniority)s <> 'unknown'
        THEN %(seniority)s
        ELSE job_postings.seniority
    END,
    min_years_experience = %(min_years_experience)s,
    salary_min = CASE
        WHEN job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL
        THEN %(salary_min)s
        ELSE job_postings.salary_min
    END,
    salary_max = CASE
        WHEN job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL
        THEN %(salary_max)s
        ELSE job_postings.salary_max
    END,
    salary_currency = CASE
        WHEN job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL
        THEN COALESCE(%(salary_currency)s, job_postings.salary_currency)
        ELSE job_postings.salary_currency
    END,
    salary_period = CASE
        WHEN job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL
        THEN COALESCE(%(salary_period)s, job_postings.salary_period)
        ELSE job_postings.salary_period
    END,
    salary_source = CASE
        WHEN (job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL)
          OR (
              job_postings.salary_min IS NOT DISTINCT FROM %(salary_min)s
              AND job_postings.salary_max IS NOT DISTINCT FROM %(salary_max)s
              AND job_postings.salary_currency IS NOT DISTINCT FROM %(salary_currency)s
              AND job_postings.salary_period IS NOT DISTINCT FROM %(salary_period)s
          )
        THEN COALESCE(NULLIF(job_postings.salary_source, ''), %(salary_source)s)
        ELSE job_postings.salary_source
    END,
    salary_annual_usd_min = CASE
        WHEN (job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL)
          OR (
              job_postings.salary_min IS NOT DISTINCT FROM %(salary_min)s
              AND job_postings.salary_max IS NOT DISTINCT FROM %(salary_max)s
              AND job_postings.salary_currency IS NOT DISTINCT FROM %(salary_currency)s
              AND job_postings.salary_period IS NOT DISTINCT FROM %(salary_period)s
          )
        THEN %(salary_annual_usd_min)s
        ELSE job_postings.salary_annual_usd_min
    END,
    salary_annual_usd_max = CASE
        WHEN (job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL)
          OR (
              job_postings.salary_min IS NOT DISTINCT FROM %(salary_min)s
              AND job_postings.salary_max IS NOT DISTINCT FROM %(salary_max)s
              AND job_postings.salary_currency IS NOT DISTINCT FROM %(salary_currency)s
              AND job_postings.salary_period IS NOT DISTINCT FROM %(salary_period)s
          )
        THEN %(salary_annual_usd_max)s
        ELSE job_postings.salary_annual_usd_max
    END,
    salary_annual_usd_mid = CASE
        WHEN (job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL)
          OR (
              job_postings.salary_min IS NOT DISTINCT FROM %(salary_min)s
              AND job_postings.salary_max IS NOT DISTINCT FROM %(salary_max)s
              AND job_postings.salary_currency IS NOT DISTINCT FROM %(salary_currency)s
              AND job_postings.salary_period IS NOT DISTINCT FROM %(salary_period)s
          )
        THEN %(salary_annual_usd_mid)s
        ELSE job_postings.salary_annual_usd_mid
    END,
    -- If ingestion concurrently wrote a different structured salary between fetch
    -- and update, keep enrichment_version = 0 so the next cycle converts it.
    enrichment_version = CASE
        WHEN (job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL)
          OR (
              job_postings.salary_min IS NOT DISTINCT FROM %(salary_min)s
              AND job_postings.salary_max IS NOT DISTINCT FROM %(salary_max)s
              AND job_postings.salary_currency IS NOT DISTINCT FROM %(salary_currency)s
              AND job_postings.salary_period IS NOT DISTINCT FROM %(salary_period)s
          )
        THEN %(enrichment_version)s
        ELSE 0
    END,
    enriched_at = NOW()
WHERE id = %(posting_id)s
"""

STALE_ANALYSIS_RUN_CLEANUP_SQL = """
UPDATE analysis_runs
SET status = 'failed',
    finished_at = NOW(),
    error_message = COALESCE(error_message, 'Marked failed after stale run lease timeout.')
WHERE job_key = %s
  AND status = 'running'
  AND started_at < NOW() - (%s * INTERVAL '1 second')
"""

START_ANALYSIS_RUN_SQL = """
INSERT INTO analysis_runs (job_key, status)
VALUES (%s, 'running')
ON CONFLICT (job_key) WHERE status = 'running' DO NOTHING
RETURNING id
"""

UPSERT_ANALYSIS_SCHEDULE_START_SQL = """
INSERT INTO analysis_schedule (
    job_key,
    status,
    last_started_at,
    last_run_id,
    updated_at
) VALUES (%s, 'running', NOW(), %s, NOW())
ON CONFLICT (job_key) DO UPDATE SET
    status = 'running',
    last_started_at = NOW(),
    next_run_at = LEAST(analysis_schedule.next_run_at, NOW()),
    last_run_id = EXCLUDED.last_run_id,
    updated_at = NOW()
"""

FINISH_ANALYSIS_RUN_SQL = """
UPDATE analysis_runs
SET status = %s,
    finished_at = NOW(),
    rows_scanned = %s,
    rows_updated = %s,
    batches_processed = %s,
    error_message = %s
WHERE id = %s
"""

UPSERT_ANALYSIS_SCHEDULE_COMPLETE_SQL = """
INSERT INTO analysis_schedule (
    job_key,
    status,
    last_finished_at,
    last_success_at,
    next_run_at,
    consecutive_failures,
    last_run_id,
    last_error,
    updated_at
) VALUES (%s, 'idle', NOW(), NOW(), %s, 0, %s, NULL, NOW())
ON CONFLICT (job_key) DO UPDATE SET
    status = 'idle',
    last_finished_at = NOW(),
    last_success_at = NOW(),
    next_run_at = EXCLUDED.next_run_at,
    consecutive_failures = 0,
    last_run_id = EXCLUDED.last_run_id,
    last_error = NULL,
    updated_at = NOW()
"""

UPSERT_ANALYSIS_SCHEDULE_FAILED_SQL = """
INSERT INTO analysis_schedule (
    job_key,
    status,
    last_finished_at,
    next_run_at,
    consecutive_failures,
    last_run_id,
    last_error,
    updated_at
) VALUES (%s, 'failed', NOW(), %s, 1, %s, %s, NOW())
ON CONFLICT (job_key) DO UPDATE SET
    status = 'failed',
    last_finished_at = NOW(),
    next_run_at = EXCLUDED.next_run_at,
    consecutive_failures = analysis_schedule.consecutive_failures + 1,
    last_run_id = EXCLUDED.last_run_id,
    last_error = EXCLUDED.last_error,
    updated_at = NOW()
"""

UPSERT_ANALYSIS_SCHEDULE_CANCELLED_SQL = """
INSERT INTO analysis_schedule (
    job_key,
    status,
    last_finished_at,
    next_run_at,
    consecutive_failures,
    last_run_id,
    last_error,
    updated_at
) VALUES (%s, 'idle', NOW(), %s, 0, %s, %s, NOW())
ON CONFLICT (job_key) DO UPDATE SET
    status = 'idle',
    last_finished_at = NOW(),
    next_run_at = EXCLUDED.next_run_at,
    last_run_id = EXCLUDED.last_run_id,
    last_error = EXCLUDED.last_error,
    updated_at = NOW()
"""

GET_ANALYSIS_SCHEDULE_SQL = """
SELECT
    job_key,
    status,
    last_started_at,
    last_finished_at,
    last_success_at,
    next_run_at,
    consecutive_failures,
    last_run_id,
    last_error,
    updated_at
FROM analysis_schedule
WHERE job_key = %s
"""


def _enrichment_to_params(update: PostingEnrichmentUpdate) -> dict[str, Any]:
    """Serialize one PostingEnrichmentUpdate into named SQL parameters."""
    return {
        "posting_id": update.posting_id,
        "skills": update.skills,
        "role_family": update.role_family,
        "city": update.city,
        "country_code": update.country_code,
        "work_mode": update.work_mode,
        "seniority": update.seniority,
        "min_years_experience": update.min_years_experience,
        "salary_min": update.salary_min,
        "salary_max": update.salary_max,
        "salary_currency": update.salary_currency,
        "salary_period": update.salary_period,
        "salary_source": update.salary_source,
        "salary_annual_usd_min": update.salary_annual_usd_min,
        "salary_annual_usd_max": update.salary_annual_usd_max,
        "salary_annual_usd_mid": update.salary_annual_usd_mid,
        "enrichment_version": update.enrichment_version,
    }


def _row_to_posting_for_enrichment(row: tuple[Any, ...]) -> JobPostingForEnrichment:
    """Decode one FETCH_ENRICHMENT_BATCH_SQL row into JobPostingForEnrichment."""
    return JobPostingForEnrichment(
        id=int(row[0]),
        title=row[1],
        company_name=row[2],
        description_text=row[3] or "",
        location=row[4],
        city=row[5],
        country_code=row[6],
        work_mode=row[7] or "unknown",
        employment_type=row[8] or "unknown",
        seniority=row[9] or "unknown",
        tags=list(row[10] or []),
        skills=list(row[11] or []),
        salary_min=float(row[12]) if row[12] is not None else None,
        salary_max=float(row[13]) if row[13] is not None else None,
        salary_currency=row[14],
        salary_period=row[15],
        salary_source=row[16],
    )


async def ensure_analysis_schema(pool: AsyncConnectionPool) -> None:
    """Apply idempotent enrichment columns, FX table, and analysis cron tables."""
    async with pool.connection() as conn, conn.transaction():
        for statement in ANALYSIS_SCHEMA_STATEMENTS:
            await conn.execute(statement)


async def upsert_fx_rates(pool: AsyncConnectionPool, rates: Sequence[FxRate]) -> int:
    """Upsert FX conversion rates into fx_rates and return the number written."""
    if not rates:
        return 0
    params_seq = [
        {
            "currency_code": rate.currency_code,
            "rate_to_usd": rate.rate_to_usd,
            "source": rate.source,
            "as_of_date": rate.as_of_date,
        }
        for rate in rates
    ]
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.executemany(UPSERT_FX_RATE_SQL, params_seq)
    return len({rate.currency_code for rate in rates})


async def get_fx_rates(pool: AsyncConnectionPool) -> dict[str, FxRate]:
    """Return all stored FX conversion rates keyed by 3-letter currency code."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(GET_FX_RATES_SQL)
        rows = await cur.fetchall()
    return {
        row[0]: FxRate(
            currency_code=row[0],
            rate_to_usd=float(row[1]),
            source=row[2],
            as_of_date=row[3],
            fetched_at=row[4],
        )
        for row in rows
    }


async def fetch_postings_for_enrichment(
    pool: AsyncConnectionPool,
    *,
    target_version: int,
    after_id: int = 0,
    limit: int = 200,
) -> list[JobPostingForEnrichment]:
    """Fetch a keyset-paginated batch of postings needing deterministic enrichment."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(FETCH_ENRICHMENT_BATCH_SQL, (after_id, target_version, limit))
        rows = await cur.fetchall()
    return [_row_to_posting_for_enrichment(row) for row in rows]


async def apply_posting_enrichments(
    pool: AsyncConnectionPool,
    updates: Sequence[PostingEnrichmentUpdate],
) -> int:
    """Persist a batch of PostingEnrichmentUpdate records in one transaction."""
    if not updates:
        return 0
    params_seq = [_enrichment_to_params(update) for update in updates]
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.executemany(APPLY_POSTING_ENRICHMENT_SQL, params_seq)
    return len(updates)


async def try_start_analysis_run(
    pool: AsyncConnectionPool,
    *,
    job_key: str,
    stale_after_seconds: int = 7200,
) -> int | None:
    """Atomically claim a running lease for job_key and mark schedule state as running."""
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(STALE_ANALYSIS_RUN_CLEANUP_SQL, (job_key, stale_after_seconds))
        await cur.execute(START_ANALYSIS_RUN_SQL, (job_key,))
        row = await cur.fetchone()
        if row is None:
            return None
        run_id = int(row[0])
        await cur.execute(UPSERT_ANALYSIS_SCHEDULE_START_SQL, (job_key, run_id))
        return run_id


async def finish_analysis_run(
    pool: AsyncConnectionPool,
    *,
    run_id: int,
    job_key: str,
    status: AnalysisRunStatus,
    rows_scanned: int,
    rows_updated: int,
    batches_processed: int,
    next_run_at: datetime,
    error_message: str | None = None,
    count_as_failure: bool = True,
) -> None:
    """Atomically record terminal run metrics and persist the next schedule state."""
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            FINISH_ANALYSIS_RUN_SQL,
            (
                status,
                rows_scanned,
                rows_updated,
                batches_processed,
                error_message,
                run_id,
            ),
        )
        if status == "completed":
            await conn.execute(
                UPSERT_ANALYSIS_SCHEDULE_COMPLETE_SQL,
                (job_key, next_run_at, run_id),
            )
        elif status == "failed" and count_as_failure:
            await conn.execute(
                UPSERT_ANALYSIS_SCHEDULE_FAILED_SQL,
                (job_key, next_run_at, run_id, error_message),
            )
        elif status == "failed":
            await conn.execute(
                UPSERT_ANALYSIS_SCHEDULE_CANCELLED_SQL,
                (job_key, next_run_at, run_id, error_message),
            )


async def get_analysis_schedule(
    pool: AsyncConnectionPool,
    job_key: str,
) -> AnalysisScheduleState | None:
    """Return the persisted cron schedule state for job_key, if any."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(GET_ANALYSIS_SCHEDULE_SQL, (job_key,))
        row = await cur.fetchone()
    if row is None:
        return None
    return AnalysisScheduleState(
        job_key=row[0],
        status=row[1],
        last_started_at=row[2],
        last_finished_at=row[3],
        last_success_at=row[4],
        next_run_at=row[5],
        consecutive_failures=int(row[6]),
        last_run_id=int(row[7]) if row[7] is not None else None,
        last_error=row[8],
        updated_at=row[9],
    )

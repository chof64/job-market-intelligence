"""PostgreSQL schema bootstrap and storage operations for job postings."""

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from psycopg_pool import AsyncConnectionPool

from schemas.jobs import (
    IngestionRunStatus,
    IngestionScheduleState,
    NormalizedJobPosting,
)

# Idempotent DDL statements run at app startup (matching AsyncPostgresSaver.setup()).
# Statements are kept separate so each executes cleanly under PgBouncer transaction pooling.
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS job_postings (
        id BIGSERIAL PRIMARY KEY,
        source TEXT NOT NULL,
        source_key TEXT NOT NULL,
        external_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL UNIQUE,
        title TEXT NOT NULL,
        company_name TEXT NOT NULL,
        description_text TEXT NOT NULL DEFAULT '',
        url TEXT NOT NULL,
        apply_url TEXT,
        location TEXT,
        city TEXT,
        country_code TEXT,
        work_mode TEXT NOT NULL DEFAULT 'unknown',
        employment_type TEXT NOT NULL DEFAULT 'unknown',
        seniority TEXT NOT NULL DEFAULT 'unknown',
        department TEXT,
        tags TEXT[] NOT NULL DEFAULT '{}',
        skills TEXT[] NOT NULL DEFAULT '{}',
        salary_min NUMERIC(12, 2),
        salary_max NUMERIC(12, 2),
        salary_currency TEXT,
        salary_period TEXT,
        posted_at TIMESTAMPTZ,
        first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        source_refs JSONB NOT NULL DEFAULT '{}'::jsonb,
        raw_metadata JSONB NOT NULL DEFAULT '{}'::jsonb
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_job_postings_posted_at
        ON job_postings (posted_at DESC NULLS LAST)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_job_postings_source
        ON job_postings (source, source_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_job_postings_country_work_mode
        ON job_postings (country_code, work_mode)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_job_postings_last_seen
        ON job_postings (last_seen_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_job_postings_tags_gin
        ON job_postings USING GIN (tags)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_job_postings_skills_gin
        ON job_postings USING GIN (skills)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_job_postings_fts
        ON job_postings USING GIN (
            to_tsvector(
                'simple',
                coalesce(title, '') || ' ' ||
                coalesce(company_name, '') || ' ' ||
                coalesce(location, '') || ' ' ||
                coalesce(description_text, '')
            )
        )
    """,
    """
    CREATE TABLE IF NOT EXISTS ingestion_runs (
        id BIGSERIAL PRIMARY KEY,
        source TEXT NOT NULL,
        source_key TEXT NOT NULL,
        started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        finished_at TIMESTAMPTZ,
        status TEXT NOT NULL,
        pages_fetched INTEGER NOT NULL DEFAULT 0,
        jobs_fetched INTEGER NOT NULL DEFAULT 0,
        jobs_upserted INTEGER NOT NULL DEFAULT 0,
        newest_posted_at TIMESTAMPTZ,
        error_message TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_ingestion_runs_active_source
        ON ingestion_runs (source_key)
        WHERE status = 'running'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_ingestion_runs_source_finished
        ON ingestion_runs (source_key, finished_at DESC NULLS LAST)
    """,
    """
    CREATE TABLE IF NOT EXISTS ingestion_schedule (
        source_key TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'idle',
        last_started_at TIMESTAMPTZ,
        last_finished_at TIMESTAMPTZ,
        last_success_at TIMESTAMPTZ,
        next_run_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        newest_posted_at TIMESTAMPTZ,
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        last_run_id BIGINT REFERENCES ingestion_runs(id) ON DELETE SET NULL,
        last_error TEXT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_ingestion_schedule_next_run
        ON ingestion_schedule (next_run_at ASC)
    """,
)

# Atomic cross-source deduplicating upsert keyed on fingerprint.
# Preserves known fields over NULL/'unknown', keeps the richer description,
# keeps salary fields coherent as a 4-tuple, unions tags/skills, and merges
# source_refs JSONB so attribution links from every board are retained.
UPSERT_JOB_POSTING_SQL = """
INSERT INTO job_postings (
    source,
    source_key,
    external_id,
    fingerprint,
    title,
    company_name,
    description_text,
    url,
    apply_url,
    location,
    city,
    country_code,
    work_mode,
    employment_type,
    seniority,
    department,
    tags,
    skills,
    salary_min,
    salary_max,
    salary_currency,
    salary_period,
    posted_at,
    source_refs,
    raw_metadata
) VALUES (
    %(source)s,
    %(source_key)s,
    %(external_id)s,
    %(fingerprint)s,
    %(title)s,
    %(company_name)s,
    %(description_text)s,
    %(url)s,
    %(apply_url)s,
    %(location)s,
    %(city)s,
    %(country_code)s,
    %(work_mode)s,
    %(employment_type)s,
    %(seniority)s,
    %(department)s,
    %(tags)s,
    %(skills)s,
    %(salary_min)s,
    %(salary_max)s,
    %(salary_currency)s,
    %(salary_period)s,
    %(posted_at)s,
    %(source_refs)s::jsonb,
    %(raw_metadata)s::jsonb
)
ON CONFLICT (fingerprint) DO UPDATE SET
    description_text = CASE
        WHEN length(EXCLUDED.description_text) > length(job_postings.description_text)
        THEN EXCLUDED.description_text
        ELSE job_postings.description_text
    END,
    apply_url = COALESCE(NULLIF(EXCLUDED.apply_url, ''), job_postings.apply_url),
    location = COALESCE(NULLIF(EXCLUDED.location, ''), job_postings.location),
    city = COALESCE(NULLIF(EXCLUDED.city, ''), job_postings.city),
    country_code = COALESCE(NULLIF(EXCLUDED.country_code, ''), job_postings.country_code),
    work_mode = CASE
        WHEN job_postings.work_mode = 'unknown' AND EXCLUDED.work_mode <> 'unknown'
        THEN EXCLUDED.work_mode
        ELSE job_postings.work_mode
    END,
    employment_type = CASE
        WHEN job_postings.employment_type = 'unknown' AND EXCLUDED.employment_type <> 'unknown'
        THEN EXCLUDED.employment_type
        ELSE job_postings.employment_type
    END,
    seniority = CASE
        WHEN job_postings.seniority = 'unknown' AND EXCLUDED.seniority <> 'unknown'
        THEN EXCLUDED.seniority
        ELSE job_postings.seniority
    END,
    department = COALESCE(NULLIF(EXCLUDED.department, ''), job_postings.department),
    tags = ARRAY(
        SELECT DISTINCT elem
        FROM unnest(job_postings.tags || EXCLUDED.tags) AS elem
        WHERE elem <> ''
        ORDER BY elem
    ),
    skills = ARRAY(
        SELECT DISTINCT elem
        FROM unnest(job_postings.skills || EXCLUDED.skills) AS elem
        WHERE elem <> ''
        ORDER BY elem
    ),
    salary_min = CASE
        WHEN job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL
        THEN EXCLUDED.salary_min
        ELSE job_postings.salary_min
    END,
    salary_max = CASE
        WHEN job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL
        THEN EXCLUDED.salary_max
        ELSE job_postings.salary_max
    END,
    salary_currency = CASE
        WHEN job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL
        THEN COALESCE(NULLIF(EXCLUDED.salary_currency, ''), job_postings.salary_currency)
        ELSE job_postings.salary_currency
    END,
    salary_period = CASE
        WHEN job_postings.salary_min IS NULL AND job_postings.salary_max IS NULL
        THEN COALESCE(NULLIF(EXCLUDED.salary_period, ''), job_postings.salary_period)
        ELSE job_postings.salary_period
    END,
    posted_at = CASE
        WHEN job_postings.posted_at IS NULL THEN EXCLUDED.posted_at
        WHEN EXCLUDED.posted_at IS NULL THEN job_postings.posted_at
        ELSE LEAST(job_postings.posted_at, EXCLUDED.posted_at)
    END,
    source_refs = job_postings.source_refs || EXCLUDED.source_refs,
    raw_metadata = job_postings.raw_metadata || EXCLUDED.raw_metadata,
    last_seen_at = NOW(),
    is_active = TRUE
"""

STALE_RUN_CLEANUP_SQL = """
UPDATE ingestion_runs
SET status = 'failed',
    finished_at = NOW(),
    error_message = COALESCE(error_message, 'Marked failed after stale run lease timeout.')
WHERE source_key = %s
  AND status = 'running'
  AND started_at < NOW() - (%s * INTERVAL '1 second')
"""

STALE_SCHEDULE_CLEANUP_SQL = """
UPDATE ingestion_schedule
SET status = 'failed',
    last_finished_at = NOW(),
    next_run_at = NOW(),
    last_error = COALESCE(last_error, 'Marked failed after stale run lease timeout.'),
    updated_at = NOW()
WHERE source_key = %s
  AND status = 'running'
  AND last_started_at < NOW() - (%s * INTERVAL '1 second')
"""

START_RUN_SQL = """
INSERT INTO ingestion_runs (source, source_key, status)
VALUES (%s, %s, 'running')
ON CONFLICT (source_key) WHERE status = 'running' DO NOTHING
RETURNING id
"""

UPSERT_SCHEDULE_START_SQL = """
INSERT INTO ingestion_schedule (
    source_key,
    source,
    status,
    last_started_at,
    last_run_id,
    updated_at
) VALUES (%s, %s, 'running', NOW(), %s, NOW())
ON CONFLICT (source_key) DO UPDATE SET
    source = EXCLUDED.source,
    status = 'running',
    last_started_at = NOW(),
    last_run_id = EXCLUDED.last_run_id,
    updated_at = NOW()
"""

FINISH_RUN_SQL = """
UPDATE ingestion_runs
SET status = %s,
    finished_at = NOW(),
    pages_fetched = %s,
    jobs_fetched = %s,
    jobs_upserted = %s,
    newest_posted_at = %s,
    error_message = %s
WHERE id = %s
"""

UPSERT_SCHEDULE_COMPLETE_SQL = """
INSERT INTO ingestion_schedule (
    source_key,
    source,
    status,
    last_finished_at,
    last_success_at,
    next_run_at,
    newest_posted_at,
    consecutive_failures,
    last_run_id,
    last_error,
    updated_at
) VALUES (%s, %s, 'idle', NOW(), NOW(), %s, %s, 0, %s, NULL, NOW())
ON CONFLICT (source_key) DO UPDATE SET
    source = EXCLUDED.source,
    status = 'idle',
    last_finished_at = NOW(),
    last_success_at = NOW(),
    next_run_at = EXCLUDED.next_run_at,
    newest_posted_at = COALESCE(EXCLUDED.newest_posted_at, ingestion_schedule.newest_posted_at),
    consecutive_failures = 0,
    last_run_id = EXCLUDED.last_run_id,
    last_error = NULL,
    updated_at = NOW()
"""

UPSERT_SCHEDULE_FAILED_SQL = """
INSERT INTO ingestion_schedule (
    source_key,
    source,
    status,
    last_finished_at,
    next_run_at,
    consecutive_failures,
    last_run_id,
    last_error,
    updated_at
) VALUES (%s, %s, 'failed', NOW(), %s, 1, %s, %s, NOW())
ON CONFLICT (source_key) DO UPDATE SET
    source = EXCLUDED.source,
    status = 'failed',
    last_finished_at = NOW(),
    next_run_at = EXCLUDED.next_run_at,
    consecutive_failures = ingestion_schedule.consecutive_failures + 1,
    last_run_id = EXCLUDED.last_run_id,
    last_error = EXCLUDED.last_error,
    updated_at = NOW()
"""

UPSERT_SCHEDULE_CANCELLED_SQL = """
INSERT INTO ingestion_schedule (
    source_key,
    source,
    status,
    last_finished_at,
    next_run_at,
    consecutive_failures,
    last_run_id,
    last_error,
    updated_at
) VALUES (%s, %s, 'idle', NOW(), %s, 0, %s, %s, NOW())
ON CONFLICT (source_key) DO UPDATE SET
    source = EXCLUDED.source,
    status = 'idle',
    last_finished_at = NOW(),
    next_run_at = EXCLUDED.next_run_at,
    last_run_id = EXCLUDED.last_run_id,
    last_error = EXCLUDED.last_error,
    updated_at = NOW()
"""

GET_SCHEDULE_SQL = """
SELECT
    source_key,
    source,
    status,
    last_started_at,
    last_finished_at,
    last_success_at,
    next_run_at,
    newest_posted_at,
    consecutive_failures,
    last_run_id,
    last_error,
    updated_at
FROM ingestion_schedule
WHERE source_key = %s
"""


def merge_postings(
    existing: NormalizedJobPosting,
    incoming: NormalizedJobPosting,
) -> NormalizedJobPosting:
    """Merge two postings sharing a fingerprint using the same rules as SQL upsert."""
    use_incoming_salary = existing.salary_min is None and existing.salary_max is None
    if existing.posted_at is None:
        posted_at = incoming.posted_at
    elif incoming.posted_at is None:
        posted_at = existing.posted_at
    else:
        posted_at = min(existing.posted_at, incoming.posted_at)

    return existing.model_copy(
        update={
            "description_text": (
                incoming.description_text
                if len(incoming.description_text) > len(existing.description_text)
                else existing.description_text
            ),
            "apply_url": incoming.apply_url or existing.apply_url,
            "location": incoming.location or existing.location,
            "city": incoming.city or existing.city,
            "country_code": incoming.country_code or existing.country_code,
            "work_mode": (
                incoming.work_mode
                if existing.work_mode == "unknown" and incoming.work_mode != "unknown"
                else existing.work_mode
            ),
            "employment_type": (
                incoming.employment_type
                if existing.employment_type == "unknown" and incoming.employment_type != "unknown"
                else existing.employment_type
            ),
            "seniority": (
                incoming.seniority
                if existing.seniority == "unknown" and incoming.seniority != "unknown"
                else existing.seniority
            ),
            "department": incoming.department or existing.department,
            "tags": sorted({t for t in [*existing.tags, *incoming.tags] if t}),
            "skills": sorted({s for s in [*existing.skills, *incoming.skills] if s}),
            "salary_min": incoming.salary_min if use_incoming_salary else existing.salary_min,
            "salary_max": incoming.salary_max if use_incoming_salary else existing.salary_max,
            "salary_currency": (
                (incoming.salary_currency or existing.salary_currency)
                if use_incoming_salary
                else existing.salary_currency
            ),
            "salary_period": (
                (incoming.salary_period or existing.salary_period)
                if use_incoming_salary
                else existing.salary_period
            ),
            "posted_at": posted_at,
            "source_refs": {**existing.source_refs, **incoming.source_refs},
            "raw_metadata": {**existing.raw_metadata, **incoming.raw_metadata},
        }
    )


def deduplicate_batch(
    postings: Sequence[NormalizedJobPosting],
) -> list[NormalizedJobPosting]:
    """Collapse duplicate fingerprints within one batch before Postgres upsert."""
    merged: dict[str, NormalizedJobPosting] = {}
    for posting in postings:
        if posting.fingerprint in merged:
            merged[posting.fingerprint] = merge_postings(merged[posting.fingerprint], posting)
        else:
            merged[posting.fingerprint] = posting
    return list(merged.values())


def _posting_to_params(posting: NormalizedJobPosting) -> dict[str, Any]:
    """Serialize one NormalizedJobPosting into named SQL parameters."""
    source_refs_payload = {
        key: ref.model_dump(mode="json") for key, ref in posting.source_refs.items()
    }
    return {
        "source": posting.source,
        "source_key": posting.source_key,
        "external_id": posting.external_id,
        "fingerprint": posting.fingerprint,
        "title": posting.title,
        "company_name": posting.company_name,
        "description_text": posting.description_text,
        "url": posting.url,
        "apply_url": posting.apply_url,
        "location": posting.location,
        "city": posting.city,
        "country_code": posting.country_code,
        "work_mode": posting.work_mode,
        "employment_type": posting.employment_type,
        "seniority": posting.seniority,
        "department": posting.department,
        "tags": posting.tags,
        "skills": posting.skills,
        "salary_min": posting.salary_min,
        "salary_max": posting.salary_max,
        "salary_currency": posting.salary_currency,
        "salary_period": posting.salary_period,
        "posted_at": posting.posted_at,
        "source_refs": json.dumps(source_refs_payload),
        "raw_metadata": json.dumps(posting.raw_metadata),
    }


async def ensure_jobs_schema(pool: AsyncConnectionPool) -> None:
    """Create job_postings and ingestion_runs tables and indexes if absent."""
    async with pool.connection() as conn, conn.transaction():
        for statement in SCHEMA_STATEMENTS:
            await conn.execute(statement)


async def upsert_job_postings(
    pool: AsyncConnectionPool,
    postings: Sequence[NormalizedJobPosting],
) -> int:
    """Upsert a batch of postings with on-save cross-source deduplication.

    Returns the number of unique deduplicated postings written in the batch.
    """
    unique_postings = deduplicate_batch(postings)
    if not unique_postings:
        return 0
    params_seq = [_posting_to_params(posting) for posting in unique_postings]
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.executemany(UPSERT_JOB_POSTING_SQL, params_seq)
    return len(unique_postings)


async def try_start_ingestion_run(
    pool: AsyncConnectionPool,
    *,
    source: str,
    source_key: str,
    stale_after_seconds: int = 7200,
) -> int | None:
    """Atomically claim a running lease and mark schedule state as running."""
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(STALE_RUN_CLEANUP_SQL, (source_key, stale_after_seconds))
        await cur.execute(STALE_SCHEDULE_CLEANUP_SQL, (source_key, stale_after_seconds))
        await cur.execute(START_RUN_SQL, (source, source_key))
        row = await cur.fetchone()
        if row is None:
            return None
        run_id = int(row[0])
        await cur.execute(UPSERT_SCHEDULE_START_SQL, (source_key, source, run_id))
        return run_id


async def finish_ingestion_run(
    pool: AsyncConnectionPool,
    *,
    run_id: int,
    source: str,
    source_key: str,
    status: IngestionRunStatus,
    pages_fetched: int,
    jobs_fetched: int,
    jobs_upserted: int,
    next_run_at: datetime,
    newest_posted_at: datetime | None = None,
    error_message: str | None = None,
    count_as_failure: bool = True,
) -> None:
    """Atomically record terminal run metrics and persist the next schedule state.

    Only advances ingestion_schedule.newest_posted_at on completed runs so a
    partial failure cannot skip older unfetched pages on retry. Set
    count_as_failure=False on clean shutdown cancellation so consecutive_failures
    is not inflated.
    """
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            FINISH_RUN_SQL,
            (
                status,
                pages_fetched,
                jobs_fetched,
                jobs_upserted,
                newest_posted_at,
                error_message,
                run_id,
            ),
        )
        if status == "completed":
            await conn.execute(
                UPSERT_SCHEDULE_COMPLETE_SQL,
                (source_key, source, next_run_at, newest_posted_at, run_id),
            )
        elif status == "failed" and count_as_failure:
            await conn.execute(
                UPSERT_SCHEDULE_FAILED_SQL,
                (source_key, source, next_run_at, run_id, error_message),
            )
        elif status == "failed":
            await conn.execute(
                UPSERT_SCHEDULE_CANCELLED_SQL,
                (source_key, source, next_run_at, run_id, error_message),
            )


async def get_ingestion_schedule(
    pool: AsyncConnectionPool,
    source_key: str,
) -> IngestionScheduleState | None:
    """Return the persisted cron schedule state for source_key, if any."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(GET_SCHEDULE_SQL, (source_key,))
        row = await cur.fetchone()
    if row is None:
        return None
    return IngestionScheduleState(
        source_key=row[0],
        source=row[1],
        status=row[2],
        last_started_at=row[3],
        last_finished_at=row[4],
        last_success_at=row[5],
        next_run_at=row[6],
        newest_posted_at=row[7],
        consecutive_failures=int(row[8]),
        last_run_id=int(row[9]) if row[9] is not None else None,
        last_error=row[10],
        updated_at=row[11],
    )

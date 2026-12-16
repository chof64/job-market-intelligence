"""Scheduled lifecycle sweep and precomputed market rollup orchestrator."""

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from psycopg_pool import AsyncConnectionPool

from data.clock import ensure_utc as _ensure_utc
from data.clock import utcnow as _utcnow
from data.ingest import compute_failure_backoff_seconds
from data.rollups.compute import (
    build_employer_stat_records,
    build_skill_pair_records,
    build_skill_stat_records,
    build_snapshot_records,
    format_attribution_rows,
)
from db.analysis import (
    finish_analysis_run,
    get_analysis_schedule,
    try_start_analysis_run,
)
from db.rollups import (
    expire_stale_postings,
    persist_market_rollups,
    query_employer_aggregates,
    query_skill_aggregates,
    query_skill_pair_aggregates,
    query_slice_attributions,
    query_snapshot_aggregates,
)
from schemas.analysis import AnalysisRunResult

logger = logging.getLogger(__name__)

ROLLUPS_JOB_KEY = "refresh_market_rollups"
DEFAULT_ROLLUP_INTERVAL_SECONDS = 24 * 3600.0
DEFAULT_FAILURE_RETRY_SECONDS = 900.0
DEFAULT_STALE_LEASE_SECONDS = 7200
MIN_SLEEP_SECONDS = 1.0


async def run_rollups_cycle(
    pool: AsyncConnectionPool,
    *,
    interval_seconds: float = DEFAULT_ROLLUP_INTERVAL_SECONDS,
    failure_retry_seconds: float = DEFAULT_FAILURE_RETRY_SECONDS,
    stale_after_seconds: int = DEFAULT_STALE_LEASE_SECONDS,
    stale_posting_days: int = 14,
    min_salary_sample: int = 5,
    min_skill_pair_count: int = 3,
    max_employers_per_slice: int = 50,
    now_fn: Callable[[], datetime] = _utcnow,
) -> AnalysisRunResult:
    """Run stale-posting expiry and recompute all market rollup tables under a row lease."""
    run_id = await try_start_analysis_run(
        pool,
        job_key=ROLLUPS_JOB_KEY,
        stale_after_seconds=stale_after_seconds,
    )
    if run_id is None:
        logger.info("Skipping %s: another run is already active", ROLLUPS_JOB_KEY)
        return AnalysisRunResult(
            job_key=ROLLUPS_JOB_KEY,
            status="skipped",
            next_run_at=now_fn() + timedelta(seconds=min(failure_retry_seconds, interval_seconds)),
        )

    rows_scanned = 0
    rows_updated = 0
    previous_failures = 0

    try:
        schedule = await get_analysis_schedule(pool, ROLLUPS_JOB_KEY)
        previous_failures = schedule.consecutive_failures if schedule is not None else 0

        expired_count = await expire_stale_postings(pool, stale_days=stale_posting_days)

        snapshot_rows = await query_snapshot_aggregates(pool)
        skill_rows = await query_skill_aggregates(pool)
        pair_rows = await query_skill_pair_aggregates(pool, min_pair_count=min_skill_pair_count)
        employer_rows = await query_employer_aggregates(pool, max_per_slice=max_employers_per_slice)
        attribution_rows = await query_slice_attributions(pool)
        rows_scanned = (
            expired_count
            + len(snapshot_rows)
            + len(skill_rows)
            + len(pair_rows)
            + len(employer_rows)
            + len(attribution_rows)
        )

        grouped_attributions: dict[tuple[str, str], list[tuple[object, object]]] = {}
        for row in attribution_rows:
            grouped_attributions.setdefault((str(row[0]), str(row[1])), []).append((row[2], row[3]))
        slice_attributions = {
            key: format_attribution_rows(pairs) for key, pairs in grouped_attributions.items()
        }

        snapshot_date = _ensure_utc(now_fn()).date()
        snapshots = build_snapshot_records(
            snapshot_rows,
            snapshot_date=snapshot_date,
            min_salary_sample=min_salary_sample,
            slice_attributions=slice_attributions,
        )
        slice_totals = {
            (snap.country_code, snap.role_family): snap.active_postings for snap in snapshots
        }
        skill_stats = build_skill_stat_records(
            skill_rows,
            slice_totals=slice_totals,
            min_salary_sample=min_salary_sample,
        )
        skill_counts = {
            (stat.country_code, stat.role_family, stat.skill): stat.posting_count
            for stat in skill_stats
        }
        skill_pairs = build_skill_pair_records(pair_rows, skill_counts=skill_counts)
        employer_stats = build_employer_stat_records(employer_rows, slice_totals=slice_totals)

        persisted = await persist_market_rollups(
            pool,
            snapshots=snapshots,
            skill_stats=skill_stats,
            skill_pairs=skill_pairs,
            employer_stats=employer_stats,
            snapshot_date=snapshot_date,
        )
        rows_updated = expired_count + persisted

        next_run_at = now_fn() + timedelta(seconds=interval_seconds)
        await finish_analysis_run(
            pool,
            run_id=run_id,
            job_key=ROLLUPS_JOB_KEY,
            status="completed",
            rows_scanned=rows_scanned,
            rows_updated=rows_updated,
            batches_processed=4,
            next_run_at=next_run_at,
        )
        logger.info(
            "Market rollups completed (%s): expired=%d snapshots=%d skills=%d pairs=%d employers=%d next_run_at=%s",
            ROLLUPS_JOB_KEY,
            expired_count,
            len(snapshots),
            len(skill_stats),
            len(skill_pairs),
            len(employer_stats),
            next_run_at.isoformat(),
        )
        return AnalysisRunResult(
            run_id=run_id,
            job_key=ROLLUPS_JOB_KEY,
            status="completed",
            rows_scanned=rows_scanned,
            rows_updated=rows_updated,
            batches_processed=4,
            next_run_at=next_run_at,
        )
    except asyncio.CancelledError:
        try:
            await asyncio.shield(
                finish_analysis_run(
                    pool,
                    run_id=run_id,
                    job_key=ROLLUPS_JOB_KEY,
                    status="failed",
                    rows_scanned=rows_scanned,
                    rows_updated=rows_updated,
                    batches_processed=0,
                    next_run_at=now_fn(),
                    error_message="Rollups refresh cancelled during shutdown.",
                    count_as_failure=False,
                )
            )
        except Exception:
            logger.exception("Could not mark cancelled rollups run %s as failed", run_id)
        raise
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"[:1000]
        backoff_seconds = compute_failure_backoff_seconds(
            previous_failures + 1,
            base_seconds=failure_retry_seconds,
            max_seconds=interval_seconds,
        )
        next_run_at = now_fn() + timedelta(seconds=backoff_seconds)
        logger.exception(
            "Market rollups failed for %s (consecutive_failures=%d, retry_in=%.0fs)",
            ROLLUPS_JOB_KEY,
            previous_failures + 1,
            backoff_seconds,
        )
        try:
            await finish_analysis_run(
                pool,
                run_id=run_id,
                job_key=ROLLUPS_JOB_KEY,
                status="failed",
                rows_scanned=rows_scanned,
                rows_updated=rows_updated,
                batches_processed=0,
                next_run_at=next_run_at,
                error_message=error_text,
            )
        except Exception:
            logger.exception("Failed to record rollups error for run %s", run_id)
        return AnalysisRunResult(
            run_id=run_id,
            job_key=ROLLUPS_JOB_KEY,
            status="failed",
            rows_scanned=rows_scanned,
            rows_updated=rows_updated,
            batches_processed=0,
            next_run_at=next_run_at,
            error_message=error_text,
        )


async def run_due_rollups(
    pool: AsyncConnectionPool,
    *,
    interval_seconds: float = DEFAULT_ROLLUP_INTERVAL_SECONDS,
    failure_retry_seconds: float = DEFAULT_FAILURE_RETRY_SECONDS,
    stale_posting_days: int = 14,
    min_salary_sample: int = 5,
    min_skill_pair_count: int = 3,
    force: bool = False,
    now_fn: Callable[[], datetime] = _utcnow,
) -> tuple[AnalysisRunResult | None, float]:
    """Run market rollups when persisted next_run_at is due (or immediately when forced)."""
    now = now_fn()
    if not force:
        schedule = await get_analysis_schedule(pool, ROLLUPS_JOB_KEY)
        if schedule is not None:
            due_at = _ensure_utc(schedule.next_run_at)
            if schedule.status == "idle" and schedule.last_success_at is not None:
                interval_due_at = _ensure_utc(schedule.last_success_at) + timedelta(
                    seconds=interval_seconds
                )
                due_at = min(due_at, interval_due_at)

            remaining = (due_at - now).total_seconds()
            if remaining > 0:
                return None, max(MIN_SLEEP_SECONDS, remaining)

    result = await run_rollups_cycle(
        pool,
        interval_seconds=interval_seconds,
        failure_retry_seconds=failure_retry_seconds,
        stale_posting_days=stale_posting_days,
        min_salary_sample=min_salary_sample,
        min_skill_pair_count=min_skill_pair_count,
        now_fn=now_fn,
    )
    if result.next_run_at is not None:
        wait_seconds = (_ensure_utc(result.next_run_at) - now_fn()).total_seconds()
        return result, max(MIN_SLEEP_SECONDS, wait_seconds)
    return result, max(MIN_SLEEP_SECONDS, min(failure_retry_seconds, interval_seconds))

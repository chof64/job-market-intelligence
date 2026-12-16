"""Deterministic enrichment pipeline, persisted cron runner, and background scheduler."""

import asyncio
import logging
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from datetime import datetime, timedelta

from psycopg_pool import AsyncConnectionPool

from api.config import Settings
from data.clock import ensure_utc as _ensure_utc
from data.clock import remaining_schedule_wait_seconds
from data.clock import utcnow as _utcnow
from data.enrich.fields import (
    extract_min_years_experience,
    extract_work_mode_from_text,
    infer_seniority_from_text,
    parse_city_and_country,
)
from data.enrich.fx import load_or_refresh_fx_rates
from data.enrich.roles import classify_role_family
from data.enrich.salary import (
    default_currency_for_country,
    extract_salary_from_text,
    normalize_salary_to_usd,
)
from data.enrich.skills import extract_skills
from data.http import JobBoardHttpClient
from data.ingest import compute_failure_backoff_seconds
from data.rollups.pipeline import DEFAULT_ROLLUP_INTERVAL_SECONDS, run_due_rollups
from db.analysis import (
    apply_posting_enrichments,
    fetch_postings_for_enrichment,
    finish_analysis_run,
    get_analysis_schedule,
    try_start_analysis_run,
)
from schemas.analysis import (
    AnalysisRunResult,
    JobPostingForEnrichment,
    PostingEnrichmentUpdate,
    SalarySource,
)
from schemas.jobs import SalaryPeriod

logger = logging.getLogger(__name__)

# Increment whenever deterministic taxonomy or parsing rules change meaningfully
# so existing postings are automatically backfilled in batches.
CURRENT_ENRICHMENT_VERSION = 1
ENRICH_JOB_KEY = "enrich_postings"

DEFAULT_ENRICH_INTERVAL_SECONDS = 3600.0
DEFAULT_FAILURE_RETRY_SECONDS = 900.0
DEFAULT_STALE_LEASE_SECONDS = 7200
BACKLOG_CONTINUATION_SECONDS = 60.0
MIN_SLEEP_SECONDS = 1.0


def enrich_posting(
    posting: JobPostingForEnrichment,
    *,
    fx_rates: Mapping[str, float] | None = None,
    enrichment_version: int = CURRENT_ENRICHMENT_VERSION,
) -> PostingEnrichmentUpdate:
    """Run all deterministic enrichment extractors on a single job posting."""
    skills = extract_skills(
        title=posting.title,
        description_text=posting.description_text,
        tags=posting.tags,
        existing_skills=posting.skills,
    )
    role_family = classify_role_family(
        posting.title,
        tags=posting.tags,
        skills=skills,
    )
    city, country_code = parse_city_and_country(
        posting.location,
        existing_city=posting.city,
        existing_country_code=posting.country_code,
    )

    work_mode = posting.work_mode
    if work_mode == "unknown":
        work_mode = extract_work_mode_from_text(
            posting.description_text,
            location=posting.location,
        )

    min_years = extract_min_years_experience(posting.description_text)

    seniority = posting.seniority
    if seniority == "unknown":
        seniority = infer_seniority_from_text(
            posting.description_text,
            min_years=min_years,
        )

    salary_min = posting.salary_min
    salary_max = posting.salary_max
    salary_currency = posting.salary_currency
    salary_period: SalaryPeriod | None = posting.salary_period
    salary_source: SalarySource | None = posting.salary_source

    if salary_min is not None or salary_max is not None:
        salary_source = salary_source or "structured"
    else:
        extracted = extract_salary_from_text(
            posting.description_text,
            fx_rates=fx_rates,
            default_currency=default_currency_for_country(country_code),
        )
        if extracted is not None:
            salary_min = extracted.salary_min
            salary_max = extracted.salary_max
            salary_currency = extracted.salary_currency
            salary_period = extracted.salary_period
            salary_source = extracted.salary_source

    usd_min, usd_max, usd_mid = normalize_salary_to_usd(
        salary_min=salary_min,
        salary_max=salary_max,
        salary_currency=salary_currency,
        salary_period=salary_period,
        fx_rates=fx_rates,
    )

    return PostingEnrichmentUpdate(
        posting_id=posting.id,
        skills=skills,
        role_family=role_family,
        city=city,
        country_code=country_code,
        work_mode=work_mode,
        seniority=seniority,
        min_years_experience=min_years,
        salary_min=salary_min,
        salary_max=salary_max,
        salary_currency=salary_currency,
        salary_period=salary_period,
        salary_source=salary_source,
        salary_annual_usd_min=usd_min,
        salary_annual_usd_max=usd_max,
        salary_annual_usd_mid=usd_mid,
        enrichment_version=enrichment_version,
    )


def _enrich_batch(
    batch: list[JobPostingForEnrichment],
    fx_rates: Mapping[str, float],
    target_version: int,
) -> list[PostingEnrichmentUpdate]:
    """Run CPU-bound regex enrichment on a batch (called via asyncio.to_thread)."""
    return [
        enrich_posting(
            posting,
            fx_rates=fx_rates,
            enrichment_version=target_version,
        )
        for posting in batch
    ]


async def run_enrichment_cycle(
    pool: AsyncConnectionPool,
    *,
    batch_size: int = 200,
    max_batches: int = 50,
    interval_seconds: float = DEFAULT_ENRICH_INTERVAL_SECONDS,
    failure_retry_seconds: float = DEFAULT_FAILURE_RETRY_SECONDS,
    stale_after_seconds: int = DEFAULT_STALE_LEASE_SECONDS,
    fx_refresh_enabled: bool = True,
    fx_refresh_hours: float = 24.0,
    http_client: JobBoardHttpClient | None = None,
    target_version: int = CURRENT_ENRICHMENT_VERSION,
    now_fn: Callable[[], datetime] = _utcnow,
) -> AnalysisRunResult:
    """Enrich pending job postings in keyset-paginated batches under a Postgres row lease."""
    run_id = await try_start_analysis_run(
        pool,
        job_key=ENRICH_JOB_KEY,
        stale_after_seconds=stale_after_seconds,
    )
    if run_id is None:
        logger.info("Skipping %s: another run is already active", ENRICH_JOB_KEY)
        return AnalysisRunResult(
            job_key=ENRICH_JOB_KEY,
            status="skipped",
            next_run_at=now_fn() + timedelta(seconds=min(failure_retry_seconds, interval_seconds)),
        )

    rows_scanned = 0
    rows_updated = 0
    batches_processed = 0
    previous_failures = 0

    try:
        schedule = await get_analysis_schedule(pool, ENRICH_JOB_KEY)
        previous_failures = schedule.consecutive_failures if schedule is not None else 0

        fx_rates = await load_or_refresh_fx_rates(
            pool,
            http_client=http_client,
            refresh_enabled=fx_refresh_enabled,
            max_age_hours=fx_refresh_hours,
            now_fn=now_fn,
        )

        last_id = 0
        has_more_backlog = False

        for _ in range(max_batches):
            batch = await fetch_postings_for_enrichment(
                pool,
                target_version=target_version,
                after_id=last_id,
                limit=batch_size,
            )
            if not batch:
                break

            updates = await asyncio.to_thread(
                _enrich_batch,
                batch,
                fx_rates,
                target_version,
            )
            updated = await apply_posting_enrichments(pool, updates)
            batches_processed += 1
            rows_scanned += len(batch)
            rows_updated += updated
            last_id = batch[-1].id

            if len(batch) < batch_size:
                break
        else:
            # Every batch was full: confirm with one cheap probe so a queue
            # that exactly fills max_batches doesn't schedule a needless
            # 60-second follow-up run just to find zero rows.
            confirm = await fetch_postings_for_enrichment(
                pool,
                target_version=target_version,
                after_id=last_id,
                limit=1,
            )
            has_more_backlog = bool(confirm)

        next_delay = (
            min(interval_seconds, BACKLOG_CONTINUATION_SECONDS)
            if has_more_backlog
            else interval_seconds
        )
        next_run_at = now_fn() + timedelta(seconds=next_delay)
        await finish_analysis_run(
            pool,
            run_id=run_id,
            job_key=ENRICH_JOB_KEY,
            status="completed",
            rows_scanned=rows_scanned,
            rows_updated=rows_updated,
            batches_processed=batches_processed,
            next_run_at=next_run_at,
        )
        logger.info(
            "Enrichment completed (%s): batches=%d scanned=%d updated=%d backlog=%s next_run_at=%s",
            ENRICH_JOB_KEY,
            batches_processed,
            rows_scanned,
            rows_updated,
            has_more_backlog,
            next_run_at.isoformat(),
        )
        return AnalysisRunResult(
            run_id=run_id,
            job_key=ENRICH_JOB_KEY,
            status="completed",
            rows_scanned=rows_scanned,
            rows_updated=rows_updated,
            batches_processed=batches_processed,
            has_more_backlog=has_more_backlog,
            next_run_at=next_run_at,
        )
    except asyncio.CancelledError:
        try:
            await asyncio.shield(
                finish_analysis_run(
                    pool,
                    run_id=run_id,
                    job_key=ENRICH_JOB_KEY,
                    status="failed",
                    rows_scanned=rows_scanned,
                    rows_updated=rows_updated,
                    batches_processed=batches_processed,
                    next_run_at=now_fn(),
                    error_message="Enrichment cancelled during shutdown.",
                    count_as_failure=False,
                )
            )
        except Exception:
            logger.exception("Could not mark cancelled enrichment run %s as failed", run_id)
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
            "Enrichment failed for %s (consecutive_failures=%d, retry_in=%.0fs)",
            ENRICH_JOB_KEY,
            previous_failures + 1,
            backoff_seconds,
        )
        try:
            await finish_analysis_run(
                pool,
                run_id=run_id,
                job_key=ENRICH_JOB_KEY,
                status="failed",
                rows_scanned=rows_scanned,
                rows_updated=rows_updated,
                batches_processed=batches_processed,
                next_run_at=next_run_at,
                error_message=error_text,
            )
        except Exception:
            logger.exception("Failed to record enrichment error for run %s", run_id)
        return AnalysisRunResult(
            run_id=run_id,
            job_key=ENRICH_JOB_KEY,
            status="failed",
            rows_scanned=rows_scanned,
            rows_updated=rows_updated,
            batches_processed=batches_processed,
            next_run_at=next_run_at,
            error_message=error_text,
        )


async def run_due_enrichment(
    pool: AsyncConnectionPool,
    *,
    interval_seconds: float,
    batch_size: int = 200,
    max_batches: int = 50,
    failure_retry_seconds: float = DEFAULT_FAILURE_RETRY_SECONDS,
    fx_refresh_enabled: bool = True,
    fx_refresh_hours: float = 24.0,
    http_client: JobBoardHttpClient | None = None,
    force: bool = False,
    now_fn: Callable[[], datetime] = _utcnow,
) -> tuple[AnalysisRunResult | None, float]:
    """Run enrichment when persisted next_run_at is due (or immediately when forced)."""
    now = now_fn()
    if not force:
        schedule = await get_analysis_schedule(pool, ENRICH_JOB_KEY)
        if schedule is not None:
            wait = remaining_schedule_wait_seconds(
                status=schedule.status,
                next_run_at=schedule.next_run_at,
                last_success_at=schedule.last_success_at,
                interval_seconds=interval_seconds,
                now=now,
                min_sleep_seconds=MIN_SLEEP_SECONDS,
            )
            if wait is not None:
                return None, wait

    result = await run_enrichment_cycle(
        pool,
        batch_size=batch_size,
        max_batches=max_batches,
        interval_seconds=interval_seconds,
        failure_retry_seconds=failure_retry_seconds,
        fx_refresh_enabled=fx_refresh_enabled,
        fx_refresh_hours=fx_refresh_hours,
        http_client=http_client,
        now_fn=now_fn,
    )
    if result.next_run_at is not None:
        wait_seconds = (_ensure_utc(result.next_run_at) - now_fn()).total_seconds()
        return result, max(MIN_SLEEP_SECONDS, wait_seconds)
    return result, max(MIN_SLEEP_SECONDS, min(failure_retry_seconds, interval_seconds))


class MarketAnalysisScheduler:
    """In-process background scheduler chaining posting enrichment and market rollups."""

    def __init__(
        self,
        pool: AsyncConnectionPool,
        *,
        enrich_interval_seconds: float = DEFAULT_ENRICH_INTERVAL_SECONDS,
        enrich_batch_size: int = 200,
        enrich_max_batches: int = 50,
        rollup_interval_seconds: float = DEFAULT_ROLLUP_INTERVAL_SECONDS,
        stale_posting_days: int = 14,
        min_salary_sample: int = 5,
        min_skill_pair_count: int = 3,
        failure_retry_seconds: float = DEFAULT_FAILURE_RETRY_SECONDS,
        fx_refresh_enabled: bool = True,
        fx_refresh_hours: float = 24.0,
        http_client: JobBoardHttpClient | None = None,
        now_fn: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._pool = pool
        self._enrich_interval_seconds = enrich_interval_seconds
        self._enrich_batch_size = enrich_batch_size
        self._enrich_max_batches = enrich_max_batches
        self._rollup_interval_seconds = rollup_interval_seconds
        self._stale_posting_days = stale_posting_days
        self._min_salary_sample = min_salary_sample
        self._min_skill_pair_count = min_skill_pair_count
        self._failure_retry_seconds = failure_retry_seconds
        self._fx_refresh_enabled = fx_refresh_enabled
        self._fx_refresh_hours = fx_refresh_hours
        self._http_client = http_client
        self._now_fn = now_fn
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        """Return whether the background analysis loop is active."""
        return self._task is not None and not self._task.done()

    def trigger_now(self) -> None:
        """Wake the scheduler immediately (e.g. after ingestion upserts new postings)."""
        self._wake_event.set()

    def start(self) -> None:
        """Start the background analysis loop (idempotent)."""
        if self.running:
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._task = asyncio.create_task(self._loop(), name="market-analysis-scheduler")
        logger.info(
            "Market analysis scheduler started (enrich_interval_hours=%.2f, rollup_interval_hours=%.2f, batch_size=%d)",
            self._enrich_interval_seconds / 3600.0,
            self._rollup_interval_seconds / 3600.0,
            self._enrich_batch_size,
        )

    async def stop(self) -> None:
        """Stop the background analysis loop cleanly on app shutdown."""
        self._stop_event.set()
        self._wake_event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        logger.info("Market analysis scheduler stopped")

    async def _run_cycle(self, *, force: bool) -> tuple[AnalysisRunResult | None, float]:
        async with AsyncExitStack() as stack:
            if self._http_client is not None:
                await stack.enter_async_context(self._http_client)
            enrich_result, enrich_wait = await run_due_enrichment(
                self._pool,
                interval_seconds=self._enrich_interval_seconds,
                batch_size=self._enrich_batch_size,
                max_batches=self._enrich_max_batches,
                failure_retry_seconds=self._failure_retry_seconds,
                fx_refresh_enabled=self._fx_refresh_enabled,
                fx_refresh_hours=self._fx_refresh_hours,
                http_client=self._http_client,
                force=force,
                now_fn=self._now_fn,
            )

        # Refresh market rollups once enrichment finishes updating postings
        # (deferring while a large backfill still has backlog batches pending).
        force_rollups = bool(
            enrich_result is not None
            and enrich_result.status == "completed"
            and enrich_result.rows_updated > 0
            and not enrich_result.has_more_backlog
        )
        _rollup_result, rollup_wait = await run_due_rollups(
            self._pool,
            interval_seconds=self._rollup_interval_seconds,
            failure_retry_seconds=self._failure_retry_seconds,
            stale_posting_days=self._stale_posting_days,
            min_salary_sample=self._min_salary_sample,
            min_skill_pair_count=self._min_skill_pair_count,
            force=force_rollups,
            now_fn=self._now_fn,
        )
        return enrich_result, max(MIN_SLEEP_SECONDS, min(enrich_wait, rollup_wait))

    async def _wait_for_next_tick(self, wait_seconds: float) -> bool:
        """Sleep until timeout, wake trigger, or stop event. Returns True if woken early."""
        stop_wait = asyncio.create_task(self._stop_event.wait())
        wake_wait = asyncio.create_task(self._wake_event.wait())
        try:
            done, pending = await asyncio.wait(
                {stop_wait, wake_wait},
                timeout=wait_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if wake_wait in done and not self._stop_event.is_set():
                self._wake_event.clear()
                return True
            return False
        except asyncio.CancelledError:
            stop_wait.cancel()
            wake_wait.cancel()
            raise

    async def _loop(self) -> None:
        force_next = False
        while not self._stop_event.is_set():
            try:
                _result, wait_seconds = await self._run_cycle(force=force_next)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in market analysis scheduler cycle")
                wait_seconds = min(self._failure_retry_seconds, self._enrich_interval_seconds)

            force_next = await self._wait_for_next_tick(wait_seconds)


def build_analysis_scheduler(
    pool: AsyncConnectionPool,
    settings: Settings,
) -> MarketAnalysisScheduler:
    """Create a configured MarketAnalysisScheduler from application settings."""
    http_client = JobBoardHttpClient(
        timeout_seconds=settings.ingest_timeout_seconds,
        max_retries=settings.ingest_max_retries,
    )
    return MarketAnalysisScheduler(
        pool,
        enrich_interval_seconds=settings.analysis_enrich_interval_hours * 3600.0,
        enrich_batch_size=settings.analysis_enrich_batch_size,
        enrich_max_batches=settings.analysis_enrich_max_batches,
        rollup_interval_seconds=settings.analysis_rollup_interval_hours * 3600.0,
        stale_posting_days=settings.analysis_stale_posting_days,
        min_salary_sample=settings.analysis_min_salary_sample,
        min_skill_pair_count=settings.analysis_min_skill_pair_count,
        fx_refresh_enabled=settings.analysis_fx_refresh_enabled,
        fx_refresh_hours=settings.analysis_fx_refresh_hours,
        http_client=http_client,
    )

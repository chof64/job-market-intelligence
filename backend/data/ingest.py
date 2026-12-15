"""Job-board ingestion orchestrator and persisted 24-hour background scheduler."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from contextlib import AsyncExitStack
from datetime import datetime, timedelta

from psycopg_pool import AsyncConnectionPool

from api.config import Settings
from data.clock import ensure_utc as _ensure_utc
from data.clock import utcnow as _utcnow
from data.http import JobBoardHttpClient
from data.sources.base import FetchOptions, JobSourceAdapter
from data.sources.registry import build_default_adapters
from db.jobs import (
    finish_ingestion_run,
    get_ingestion_schedule,
    try_start_ingestion_run,
    upsert_job_postings,
)
from schemas.jobs import IngestionRunResult

logger = logging.getLogger(__name__)

# Overlap window subtracted from the previous watermark so postings created
# near the exact timestamp of the previous run are not missed.
INCREMENTAL_OVERLAP_SECONDS = 300
DEFAULT_STALE_LEASE_SECONDS = 7200
DEFAULT_INTERVAL_SECONDS = 24 * 3600.0
DEFAULT_FAILURE_RETRY_SECONDS = 900.0
MIN_SLEEP_SECONDS = 1.0


def compute_failure_backoff_seconds(
    consecutive_failures: int,
    *,
    base_seconds: float = DEFAULT_FAILURE_RETRY_SECONDS,
    max_seconds: float = DEFAULT_INTERVAL_SECONDS,
) -> float:
    """Compute bounded exponential backoff (15m, 30m, 1h, ...) after failures."""
    exponent = max(0, consecutive_failures - 1)
    backoff = base_seconds * (2 ** min(exponent, 6))
    return max(MIN_SLEEP_SECONDS, min(backoff, max_seconds))


async def ingest_source(
    pool: AsyncConnectionPool,
    adapter: JobSourceAdapter,
    *,
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
    max_pages: int = 10,
    page_delay_seconds: float = 1.0,
    incremental: bool = True,
    stale_after_seconds: int = DEFAULT_STALE_LEASE_SECONDS,
    overlap_seconds: int = INCREMENTAL_OVERLAP_SECONDS,
    failure_retry_seconds: float = DEFAULT_FAILURE_RETRY_SECONDS,
    now_fn: Callable[[], datetime] = _utcnow,
) -> IngestionRunResult:
    """Fetch, normalize, and upsert postings for one source adapter.

    Reads watermark and failure count from ingestion_schedule, uses a row-based
    running lease in ingestion_runs (PgBouncer-safe), and persists the next
    scheduled run time atomically so cron state survives restarts.
    """
    desc = adapter.descriptor
    run_id = await try_start_ingestion_run(
        pool,
        source=desc.source,
        source_key=desc.source_key,
        stale_after_seconds=stale_after_seconds,
    )
    if run_id is None:
        logger.info("Skipping ingestion for %s: another run is already active", desc.source_key)
        return IngestionRunResult(
            source=desc.source,
            source_key=desc.source_key,
            status="skipped",
            next_run_at=now_fn() + timedelta(seconds=min(failure_retry_seconds, interval_seconds)),
        )

    pages_fetched = 0
    jobs_fetched = 0
    jobs_upserted = 0
    newest_posted_at: datetime | None = None
    previous_failures = 0

    try:
        # Read watermark and failure count after acquiring the lease so overlapping
        # rollout workers cannot act on pre-lock state.
        schedule = await get_ingestion_schedule(pool, desc.source_key)
        previous_watermark = (
            _ensure_utc(schedule.newest_posted_at)
            if schedule is not None and schedule.newest_posted_at is not None
            else None
        )
        previous_failures = schedule.consecutive_failures if schedule is not None else 0
        newest_posted_at = previous_watermark
        since: datetime | None = None
        if incremental and desc.supports_incremental and previous_watermark is not None:
            since = previous_watermark - timedelta(seconds=overlap_seconds)

        options = FetchOptions(
            max_pages=max_pages,
            since=since,
            page_delay_seconds=page_delay_seconds,
        )

        async for batch in adapter.iter_batches(options):
            pages_fetched += 1
            jobs_fetched += len(batch)
            watermark_cap = _ensure_utc(now_fn())
            for posting in batch:
                if posting.posted_at is not None:
                    candidate = min(_ensure_utc(posting.posted_at), watermark_cap)
                    if newest_posted_at is None or candidate > newest_posted_at:
                        newest_posted_at = candidate
            jobs_upserted += await upsert_job_postings(pool, batch)

        next_run_at = now_fn() + timedelta(seconds=interval_seconds)
        await finish_ingestion_run(
            pool,
            run_id=run_id,
            source=desc.source,
            source_key=desc.source_key,
            status="completed",
            pages_fetched=pages_fetched,
            jobs_fetched=jobs_fetched,
            jobs_upserted=jobs_upserted,
            next_run_at=next_run_at,
            newest_posted_at=newest_posted_at,
        )
        logger.info(
            "Ingestion completed for %s: pages=%d fetched=%d upserted=%d next_run_at=%s",
            desc.source_key,
            pages_fetched,
            jobs_fetched,
            jobs_upserted,
            next_run_at.isoformat(),
        )
        return IngestionRunResult(
            run_id=run_id,
            source=desc.source,
            source_key=desc.source_key,
            status="completed",
            pages_fetched=pages_fetched,
            jobs_fetched=jobs_fetched,
            jobs_upserted=jobs_upserted,
            newest_posted_at=newest_posted_at,
            next_run_at=next_run_at,
        )
    except asyncio.CancelledError:
        # Leave next_run_at at now without incrementing consecutive_failures so
        # a clean redeploy resumes promptly instead of backing off.
        try:
            await asyncio.shield(
                finish_ingestion_run(
                    pool,
                    run_id=run_id,
                    source=desc.source,
                    source_key=desc.source_key,
                    status="failed",
                    pages_fetched=pages_fetched,
                    jobs_fetched=jobs_fetched,
                    jobs_upserted=jobs_upserted,
                    next_run_at=now_fn(),
                    newest_posted_at=newest_posted_at,
                    error_message="Ingestion cancelled during shutdown.",
                    count_as_failure=False,
                )
            )
        except Exception:
            logger.exception("Could not mark cancelled ingestion run %s as failed", run_id)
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
            "Ingestion failed for %s (consecutive_failures=%d, retry_in=%.0fs)",
            desc.source_key,
            previous_failures + 1,
            backoff_seconds,
        )
        try:
            await finish_ingestion_run(
                pool,
                run_id=run_id,
                source=desc.source,
                source_key=desc.source_key,
                status="failed",
                pages_fetched=pages_fetched,
                jobs_fetched=jobs_fetched,
                jobs_upserted=jobs_upserted,
                next_run_at=next_run_at,
                newest_posted_at=newest_posted_at,
                error_message=error_text,
            )
        except Exception:
            logger.exception("Failed to record ingestion error for run %s", run_id)
        return IngestionRunResult(
            run_id=run_id,
            source=desc.source,
            source_key=desc.source_key,
            status="failed",
            pages_fetched=pages_fetched,
            jobs_fetched=jobs_fetched,
            jobs_upserted=jobs_upserted,
            newest_posted_at=newest_posted_at,
            next_run_at=next_run_at,
            error_message=error_text,
        )


async def ingest_due_sources(
    pool: AsyncConnectionPool,
    adapters: Sequence[JobSourceAdapter],
    *,
    interval_seconds: float,
    max_pages: int = 10,
    page_delay_seconds: float = 1.0,
    failure_retry_seconds: float = DEFAULT_FAILURE_RETRY_SECONDS,
    now_fn: Callable[[], datetime] = _utcnow,
) -> tuple[list[IngestionRunResult], float]:
    """Run ingestion for every adapter whose persisted next_run_at is due.

    Reads persisted cron state from ingestion_schedule so restarts respect both
    24h cooldowns and failure backoff windows without re-running prematurely.
    """
    results: list[IngestionRunResult] = []
    next_wait = interval_seconds

    for adapter in adapters:
        source_key = adapter.descriptor.source_key
        schedule = await get_ingestion_schedule(pool, source_key)
        now = now_fn()

        if schedule is not None:
            due_at = _ensure_utc(schedule.next_run_at)
            # If INGEST_INTERVAL_HOURS was lowered since the last success, honor the shorter cap.
            if schedule.status == "idle" and schedule.last_success_at is not None:
                interval_due_at = _ensure_utc(schedule.last_success_at) + timedelta(
                    seconds=interval_seconds
                )
                due_at = min(due_at, interval_due_at)

            remaining = (due_at - now).total_seconds()
            if remaining > 0:
                next_wait = min(next_wait, max(MIN_SLEEP_SECONDS, remaining))
                continue

        result = await ingest_source(
            pool,
            adapter,
            interval_seconds=interval_seconds,
            max_pages=max_pages,
            page_delay_seconds=page_delay_seconds,
            incremental=True,
            failure_retry_seconds=failure_retry_seconds,
            now_fn=now_fn,
        )
        results.append(result)
        if result.next_run_at is not None:
            wait_for_source = (_ensure_utc(result.next_run_at) - now_fn()).total_seconds()
            next_wait = min(next_wait, max(MIN_SLEEP_SECONDS, wait_for_source))
        elif result.status in {"failed", "skipped"}:
            next_wait = min(next_wait, min(failure_retry_seconds, interval_seconds))

    return results, max(MIN_SLEEP_SECONDS, next_wait)


class JobIngestionScheduler:
    """In-process async background loop backed by persisted Postgres cron state."""

    def __init__(
        self,
        pool: AsyncConnectionPool,
        adapters: Sequence[JobSourceAdapter],
        *,
        interval_seconds: float,
        max_pages: int = 10,
        page_delay_seconds: float = 1.0,
        failure_retry_seconds: float = DEFAULT_FAILURE_RETRY_SECONDS,
        http_client: JobBoardHttpClient | None = None,
        on_postings_upserted: Callable[[], None] | None = None,
        now_fn: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._pool = pool
        self._adapters = list(adapters)
        self._interval_seconds = interval_seconds
        self._max_pages = max_pages
        self._page_delay_seconds = page_delay_seconds
        self._failure_retry_seconds = failure_retry_seconds
        self._http_client = http_client
        self._on_postings_upserted = on_postings_upserted
        self._now_fn = now_fn
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        """Return whether the scheduler background task is active."""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start the background refresh loop (idempotent)."""
        if self.running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="job-ingestion-scheduler")
        logger.info(
            "Job ingestion scheduler started (sources=%s, interval_hours=%.2f)",
            [a.descriptor.source_key for a in self._adapters],
            self._interval_seconds / 3600.0,
        )

    async def stop(self) -> None:
        """Stop the background refresh loop cleanly on app shutdown."""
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
        logger.info("Job ingestion scheduler stopped")

    async def _run_cycle(self) -> tuple[list[IngestionRunResult], float]:
        async with AsyncExitStack() as stack:
            if self._http_client is not None:
                await stack.enter_async_context(self._http_client)
            results, wait_seconds = await ingest_due_sources(
                self._pool,
                self._adapters,
                interval_seconds=self._interval_seconds,
                max_pages=self._max_pages,
                page_delay_seconds=self._page_delay_seconds,
                failure_retry_seconds=self._failure_retry_seconds,
                now_fn=self._now_fn,
            )
        # Note: jobs_upserted counts unique fingerprints per batch, so re-seen
        # duplicates also wake enrichment. The forced run is a cheap no-op when
        # nothing is pending, which beats tracking true inserts here.
        if self._on_postings_upserted is not None and any(r.jobs_upserted > 0 for r in results):
            try:
                self._on_postings_upserted()
            except Exception:
                logger.exception("Post-ingestion wake callback failed")
        return results, wait_seconds

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                _results, wait_seconds = await self._run_cycle()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in job ingestion scheduler cycle")
                wait_seconds = min(self._failure_retry_seconds, self._interval_seconds)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_seconds)
            except TimeoutError:
                continue


def build_ingestion_scheduler(
    pool: AsyncConnectionPool,
    settings: Settings,
    *,
    on_postings_upserted: Callable[[], None] | None = None,
) -> JobIngestionScheduler:
    """Create a configured JobIngestionScheduler from application settings."""
    http_client = JobBoardHttpClient(
        timeout_seconds=settings.ingest_timeout_seconds,
        max_retries=settings.ingest_max_retries,
    )
    adapters = build_default_adapters(http_client)
    return JobIngestionScheduler(
        pool,
        adapters,
        interval_seconds=settings.ingest_interval_hours * 3600.0,
        max_pages=settings.ingest_max_pages,
        page_delay_seconds=settings.ingest_page_delay_seconds,
        http_client=http_client,
        on_postings_upserted=on_postings_upserted,
    )

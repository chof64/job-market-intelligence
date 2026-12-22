"""Unit tests for ingestion orchestration, persisted cron state, and lifespan wiring."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

import api.main
import data.ingest
from api.config import Settings
from data.ingest import (
    JobIngestionScheduler,
    compute_failure_backoff_seconds,
    ingest_due_sources,
    ingest_source,
)
from data.normalize import compute_posting_fingerprint
from data.sources.base import FetchOptions
from db.lifespan import Database
from schemas.jobs import IngestionScheduleState, NormalizedJobPosting, SourceDescriptor


class FakeAdapter:
    """In-memory JobSourceAdapter for testing orchestration and scheduling."""

    def __init__(
        self,
        source_key: str,
        batches: list[list[NormalizedJobPosting]] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self._descriptor = SourceDescriptor(
            source="fake",
            source_key=source_key,
            display_name=f"Fake ({source_key})",
            attribution_url="https://example.test",
            supports_incremental=True,
        )
        self._batches = batches or []
        self._error = error
        self.received_options: list[FetchOptions] = []

    @property
    def descriptor(self) -> SourceDescriptor:
        return self._descriptor

    async def iter_batches(
        self,
        options: FetchOptions,
    ) -> AsyncIterator[list[NormalizedJobPosting]]:
        self.received_options.append(options)
        if self._error is not None:
            raise self._error
        for batch in self._batches:
            yield batch


def _sample_posting(source_key: str, external_id: str, posted_at: datetime) -> NormalizedJobPosting:
    return NormalizedJobPosting(
        source="fake",
        source_key=source_key,
        external_id=external_id,
        fingerprint=compute_posting_fingerprint(
            company_name="Acme",
            title=f"Engineer {external_id}",
            location="London",
        ),
        title=f"Engineer {external_id}",
        company_name="Acme",
        description_text="Build reliable services.",
        url=f"https://example.test/jobs/{external_id}",
        location="London",
        posted_at=posted_at,
    )


def test_compute_failure_backoff_doubles_and_caps() -> None:
    assert compute_failure_backoff_seconds(1, base_seconds=900, max_seconds=86400) == 900
    assert compute_failure_backoff_seconds(2, base_seconds=900, max_seconds=86400) == 1800
    assert compute_failure_backoff_seconds(3, base_seconds=900, max_seconds=86400) == 3600
    assert compute_failure_backoff_seconds(10, base_seconds=900, max_seconds=3600) == 3600


def test_ingest_source_streams_batches_and_persists_next_run(monkeypatch: MonkeyPatch) -> None:
    now = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    prev_watermark = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
    new_posted = datetime(2026, 12, 14, 8, 30, tzinfo=UTC)
    upserted: list[list[NormalizedJobPosting]] = []
    finished: dict[str, Any] = {}

    async def fake_schedule(pool: Any, source_key: str) -> IngestionScheduleState | None:
        _ = pool
        return IngestionScheduleState(
            source_key=source_key,
            source="fake",
            status="idle",
            last_success_at=prev_watermark,
            next_run_at=now,
            newest_posted_at=prev_watermark,
            consecutive_failures=0,
        )

    async def fake_start(pool: Any, **kwargs: Any) -> int:
        _ = (pool, kwargs)
        return 42

    async def fake_upsert(pool: Any, postings: list[NormalizedJobPosting]) -> int:
        _ = pool
        upserted.append(list(postings))
        return len(postings)

    async def fake_finish(pool: Any, **kwargs: Any) -> None:
        _ = pool
        finished.update(kwargs)

    monkeypatch.setattr(data.ingest, "get_ingestion_schedule", fake_schedule)
    monkeypatch.setattr(data.ingest, "try_start_ingestion_run", fake_start)
    monkeypatch.setattr(data.ingest, "upsert_job_postings", fake_upsert)
    monkeypatch.setattr(data.ingest, "finish_ingestion_run", fake_finish)

    adapter = FakeAdapter(
        "fake_uk",
        batches=[
            [_sample_posting("fake_uk", "1", new_posted)],
            [_sample_posting("fake_uk", "2", prev_watermark)],
        ],
    )

    result = asyncio.run(
        ingest_source(
            None,  # type: ignore[arg-type]
            adapter,
            interval_seconds=24 * 3600.0,
            overlap_seconds=300,
            now_fn=lambda: now,
        )
    )

    assert result.status == "completed"
    assert result.run_id == 42
    assert result.pages_fetched == 2
    assert result.jobs_fetched == 2
    assert result.jobs_upserted == 2
    assert result.newest_posted_at == new_posted
    assert result.next_run_at == now + timedelta(hours=24)
    assert adapter.received_options[0].since == prev_watermark - timedelta(seconds=300)
    assert len(upserted) == 2
    assert finished["status"] == "completed"
    assert finished["next_run_at"] == now + timedelta(hours=24)


def test_ingest_source_skips_when_lease_is_busy_without_reading_schedule(
    monkeypatch: MonkeyPatch,
) -> None:
    schedule_reads = 0

    async def fake_schedule(pool: Any, source_key: str) -> IngestionScheduleState | None:
        nonlocal schedule_reads
        _ = (pool, source_key)
        schedule_reads += 1
        return None

    async def fake_start(pool: Any, **kwargs: Any) -> int | None:
        _ = (pool, kwargs)
        return None

    monkeypatch.setattr(data.ingest, "get_ingestion_schedule", fake_schedule)
    monkeypatch.setattr(data.ingest, "try_start_ingestion_run", fake_start)
    adapter = FakeAdapter("fake_uk")

    result = asyncio.run(ingest_source(None, adapter))  # type: ignore[arg-type]
    assert result.status == "skipped"
    assert schedule_reads == 0
    assert adapter.received_options == []


def test_ingest_source_cancellation_does_not_count_as_failure(monkeypatch: MonkeyPatch) -> None:
    finished: dict[str, Any] = {}

    async def fake_start(pool: Any, **kwargs: Any) -> int:
        _ = (pool, kwargs)
        return 11

    async def fake_schedule(pool: Any, source_key: str) -> IngestionScheduleState | None:
        _ = (pool, source_key)
        return None

    async def fake_finish(pool: Any, **kwargs: Any) -> None:
        _ = pool
        finished.update(kwargs)

    monkeypatch.setattr(data.ingest, "try_start_ingestion_run", fake_start)
    monkeypatch.setattr(data.ingest, "get_ingestion_schedule", fake_schedule)
    monkeypatch.setattr(data.ingest, "finish_ingestion_run", fake_finish)

    adapter = FakeAdapter("fake_uk", error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ingest_source(None, adapter))  # type: ignore[arg-type]

    assert finished["status"] == "failed"
    assert finished["count_as_failure"] is False


def test_ingest_source_clamps_future_posted_at_watermark(monkeypatch: MonkeyPatch) -> None:
    now = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    far_future = datetime(2030, 1, 1, 0, 0, tzinfo=UTC)
    finished: dict[str, Any] = {}

    async def fake_start(pool: Any, **kwargs: Any) -> int:
        _ = (pool, kwargs)
        return 51

    async def fake_schedule(pool: Any, source_key: str) -> IngestionScheduleState | None:
        _ = (pool, source_key)
        return None

    async def fake_upsert(pool: Any, postings: list[NormalizedJobPosting]) -> int:
        _ = pool
        return len(postings)

    async def fake_finish(pool: Any, **kwargs: Any) -> None:
        _ = pool
        finished.update(kwargs)

    monkeypatch.setattr(data.ingest, "try_start_ingestion_run", fake_start)
    monkeypatch.setattr(data.ingest, "get_ingestion_schedule", fake_schedule)
    monkeypatch.setattr(data.ingest, "upsert_job_postings", fake_upsert)
    monkeypatch.setattr(data.ingest, "finish_ingestion_run", fake_finish)

    adapter = FakeAdapter(
        "fake_uk",
        batches=[[_sample_posting("fake_uk", "future", far_future)]],
    )
    result = asyncio.run(ingest_source(None, adapter, now_fn=lambda: now))  # type: ignore[arg-type]

    assert result.status == "completed"
    assert result.newest_posted_at == now
    assert finished["newest_posted_at"] == now


def test_ingest_source_releases_lease_when_schedule_read_fails_or_cancels(
    monkeypatch: MonkeyPatch,
) -> None:
    finished_events: list[dict[str, Any]] = []

    async def fake_start(pool: Any, **kwargs: Any) -> int:
        _ = (pool, kwargs)
        return 61

    async def fake_finish(pool: Any, **kwargs: Any) -> None:
        _ = pool
        finished_events.append(kwargs)

    async def failing_schedule(pool: Any, source_key: str) -> IngestionScheduleState | None:
        _ = (pool, source_key)
        raise RuntimeError("pool hiccup")

    monkeypatch.setattr(data.ingest, "try_start_ingestion_run", fake_start)
    monkeypatch.setattr(data.ingest, "finish_ingestion_run", fake_finish)
    monkeypatch.setattr(data.ingest, "get_ingestion_schedule", failing_schedule)

    result = asyncio.run(ingest_source(None, FakeAdapter("fake_uk")))  # type: ignore[arg-type]
    assert result.status == "failed"
    assert finished_events[-1]["run_id"] == 61
    assert finished_events[-1]["status"] == "failed"

    async def cancelling_schedule(pool: Any, source_key: str) -> IngestionScheduleState | None:
        _ = (pool, source_key)
        raise asyncio.CancelledError()

    monkeypatch.setattr(data.ingest, "get_ingestion_schedule", cancelling_schedule)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ingest_source(None, FakeAdapter("fake_uk")))  # type: ignore[arg-type]
    assert finished_events[-1]["run_id"] == 61
    assert finished_events[-1]["count_as_failure"] is False


def test_ingest_source_persists_exponential_backoff_on_failure(monkeypatch: MonkeyPatch) -> None:
    now = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    finished: dict[str, Any] = {}

    async def fake_schedule(pool: Any, source_key: str) -> IngestionScheduleState | None:
        _ = pool
        return IngestionScheduleState(
            source_key=source_key,
            source="fake",
            status="failed",
            next_run_at=now - timedelta(minutes=1),
            consecutive_failures=2,
        )

    async def fake_start(pool: Any, **kwargs: Any) -> int:
        _ = (pool, kwargs)
        return 7

    async def fake_finish(pool: Any, **kwargs: Any) -> None:
        _ = pool
        finished.update(kwargs)

    monkeypatch.setattr(data.ingest, "get_ingestion_schedule", fake_schedule)
    monkeypatch.setattr(data.ingest, "try_start_ingestion_run", fake_start)
    monkeypatch.setattr(data.ingest, "finish_ingestion_run", fake_finish)

    adapter = FakeAdapter("fake_com", error=RuntimeError("upstream 503"))
    result = asyncio.run(
        ingest_source(
            None,  # type: ignore[arg-type]
            adapter,
            interval_seconds=24 * 3600.0,
            failure_retry_seconds=900.0,
            now_fn=lambda: now,
        )
    )

    assert result.status == "failed"
    assert result.run_id == 7
    assert "upstream 503" in (result.error_message or "")
    # 3rd consecutive failure => 900 * 2^(3-1) = 3600s (1 hour).
    assert result.next_run_at == now + timedelta(seconds=3600)
    assert finished["status"] == "failed"
    assert finished["next_run_at"] == now + timedelta(seconds=3600)


def test_ingest_due_sources_respects_persisted_state_across_restart(
    monkeypatch: MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    started_keys: list[str] = []

    async def fake_schedule(pool: Any, source_key: str) -> IngestionScheduleState | None:
        _ = pool
        if source_key == "fresh_source":
            return IngestionScheduleState(
                source_key=source_key,
                source="fake",
                status="idle",
                last_success_at=now - timedelta(hours=6),
                next_run_at=now + timedelta(hours=18),
            )
        if source_key == "backoff_source":
            # Simulates a restart 1 minute after a failure with 14m backoff left.
            return IngestionScheduleState(
                source_key=source_key,
                source="fake",
                status="failed",
                last_finished_at=now - timedelta(minutes=1),
                next_run_at=now + timedelta(minutes=14),
                consecutive_failures=1,
            )
        return IngestionScheduleState(
            source_key=source_key,
            source="fake",
            status="idle",
            last_success_at=now - timedelta(hours=25),
            next_run_at=now - timedelta(hours=1),
        )

    async def fake_ingest_source(pool: Any, adapter: Any, **kwargs: Any) -> Any:
        _ = (pool, kwargs)
        started_keys.append(adapter.descriptor.source_key)
        return data.ingest.IngestionRunResult(
            run_id=3,
            source="fake",
            source_key=adapter.descriptor.source_key,
            status="completed",
            next_run_at=now + timedelta(hours=24),
        )

    monkeypatch.setattr(data.ingest, "get_ingestion_schedule", fake_schedule)
    monkeypatch.setattr(data.ingest, "ingest_source", fake_ingest_source)

    results, next_wait = asyncio.run(
        ingest_due_sources(
            None,  # type: ignore[arg-type]
            [
                FakeAdapter("fresh_source"),
                FakeAdapter("backoff_source"),
                FakeAdapter("due_source"),
            ],
            interval_seconds=24 * 3600.0,
            now_fn=lambda: now,
        )
    )

    assert started_keys == ["due_source"]
    assert len(results) == 1
    # Next wakeup is the persisted 14-minute backoff for backoff_source.
    assert next_wait == pytest.approx(14 * 60.0)


def test_ingest_due_sources_honors_shortened_interval_after_restart(
    monkeypatch: MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    started_keys: list[str] = []

    async def fake_schedule(pool: Any, source_key: str) -> IngestionScheduleState | None:
        _ = pool
        # Previously scheduled 24h ahead, but interval was shortened to 6h after restart.
        return IngestionScheduleState(
            source_key=source_key,
            source="fake",
            status="idle",
            last_success_at=now - timedelta(hours=8),
            next_run_at=now + timedelta(hours=16),
        )

    async def fake_ingest_source(pool: Any, adapter: Any, **kwargs: Any) -> Any:
        _ = (pool, kwargs)
        started_keys.append(adapter.descriptor.source_key)
        return data.ingest.IngestionRunResult(
            run_id=4,
            source="fake",
            source_key=adapter.descriptor.source_key,
            status="completed",
            next_run_at=now + timedelta(hours=6),
        )

    monkeypatch.setattr(data.ingest, "get_ingestion_schedule", fake_schedule)
    monkeypatch.setattr(data.ingest, "ingest_source", fake_ingest_source)

    _results, next_wait = asyncio.run(
        ingest_due_sources(
            None,  # type: ignore[arg-type]
            [FakeAdapter("shortened_source")],
            interval_seconds=6 * 3600.0,
            now_fn=lambda: now,
        )
    )

    assert started_keys == ["shortened_source"]
    assert next_wait == pytest.approx(6 * 3600.0)


def test_scheduler_starts_runs_cycle_and_stops_cleanly(monkeypatch: MonkeyPatch) -> None:
    cycle_ran = asyncio.Event()

    async def fake_due(pool: Any, adapters: Any, **kwargs: Any) -> tuple[list[Any], float]:
        _ = (pool, adapters, kwargs)
        cycle_ran.set()
        return [], 3600.0

    monkeypatch.setattr(data.ingest, "ingest_due_sources", fake_due)

    async def run() -> None:
        scheduler = JobIngestionScheduler(
            None,  # type: ignore[arg-type]
            [FakeAdapter("fake_com")],
            interval_seconds=24 * 3600.0,
        )
        scheduler.start()
        assert scheduler.running is True
        await asyncio.wait_for(cycle_ran.wait(), timeout=2.0)
        await scheduler.stop()
        assert scheduler.running is False

    asyncio.run(run())


def test_app_lifespan_starts_and_stops_scheduler_when_db_configured(
    monkeypatch: MonkeyPatch,
) -> None:
    events: list[str] = []
    wired_callbacks: list[Any] = []

    class FakeIngestionScheduler:
        def start(self) -> None:
            events.append("ingest:start")

        async def stop(self) -> None:
            events.append("ingest:stop")

    class FakeAnalysisScheduler:
        def start(self) -> None:
            events.append("analysis:start")

        async def stop(self) -> None:
            events.append("analysis:stop")

        def trigger_now(self) -> None:
            events.append("analysis:trigger")

    class FakeCleanupScheduler:
        def start(self) -> None:
            events.append("cleanup:start")

        async def stop(self) -> None:
            events.append("cleanup:stop")

    fake_analysis = FakeAnalysisScheduler()
    fake_cleanup = FakeCleanupScheduler()

    @asynccontextmanager
    async def fake_db_lifespan(_settings: Settings):
        yield Database(pool=object(), checkpointer=object())  # type: ignore[arg-type]

    def fake_build_ingest(
        _pool: Any,
        _settings: Settings,
        *,
        on_postings_upserted: Any = None,
    ) -> FakeIngestionScheduler:
        wired_callbacks.append(on_postings_upserted)
        return FakeIngestionScheduler()

    monkeypatch.setattr(api.main, "database_lifespan", fake_db_lifespan)
    monkeypatch.setattr(api.main, "build_ingestion_scheduler", fake_build_ingest)
    monkeypatch.setattr(
        api.main,
        "build_analysis_scheduler",
        lambda _pool, _settings: fake_analysis,
    )
    monkeypatch.setattr(
        api.main,
        "build_chat_cleanup_scheduler",
        lambda _pool, _retention_days, _interval_seconds, checkpointer=None: fake_cleanup,
    )

    app = api.main.create_app()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert app.state.ingestion_scheduler is not None
        assert app.state.analysis_scheduler is fake_analysis
        assert app.state.chat_cleanup_scheduler is fake_cleanup

    assert app.state.ingestion_scheduler is None
    assert app.state.analysis_scheduler is None
    assert app.state.chat_cleanup_scheduler is None
    assert len(wired_callbacks) == 1
    assert wired_callbacks[0] == fake_analysis.trigger_now
    assert events == [
        "analysis:start",
        "ingest:start",
        "cleanup:start",
        "ingest:stop",
        "analysis:stop",
        "cleanup:stop",
    ]

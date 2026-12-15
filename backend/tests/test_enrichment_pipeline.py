"""Unit tests for enrichment pipeline orchestration, scheduler wakeups, and post-ingest hook."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pytest import MonkeyPatch

import data.enrich.pipeline as pipeline_mod
import data.ingest as ingest_mod
from data.enrich.pipeline import (
    BACKLOG_CONTINUATION_SECONDS,
    CURRENT_ENRICHMENT_VERSION,
    ENRICH_JOB_KEY,
    MarketAnalysisScheduler,
    enrich_posting,
    run_due_enrichment,
    run_enrichment_cycle,
)
from data.ingest import JobIngestionScheduler
from schemas.analysis import (
    AnalysisRunResult,
    AnalysisScheduleState,
    JobPostingForEnrichment,
    PostingEnrichmentUpdate,
)
from schemas.jobs import IngestionRunResult


def _posting(posting_id: int = 1, **overrides: Any) -> JobPostingForEnrichment:
    base: dict[str, Any] = {
        "id": posting_id,
        "title": "Senior Backend Engineer",
        "company_name": "Acme",
        "description_text": (
            "Build scalable APIs using Python, FastAPI, PostgreSQL, Docker, and Kubernetes. "
            "Requires 5+ years of backend engineering experience. Hybrid 2 days per week in the office. "
            "Salary: £80,000 - £100,000 per year."
        ),
        "location": "London, United Kingdom",
        "country_code": "GB",
        "tags": ["Postgres", "K8s"],
    }
    base.update(overrides)
    return JobPostingForEnrichment(**base)


def test_enrich_posting_extracts_jd_salary_and_normalizes_to_usd() -> None:
    update = enrich_posting(_posting(), fx_rates={"USD": 1.0, "GBP": 1.25})
    assert update.posting_id == 1
    assert update.role_family == "backend_engineering"
    assert update.city == "London"
    assert update.country_code == "GB"
    assert update.work_mode == "hybrid"
    assert update.seniority == "senior"
    assert update.min_years_experience == 5
    assert {"Docker", "FastAPI", "Kubernetes", "PostgreSQL", "Python"}.issubset(set(update.skills))
    assert update.salary_min == 80000.0
    assert update.salary_max == 100000.0
    assert update.salary_currency == "GBP"
    assert update.salary_period == "annual"
    assert update.salary_source == "extracted"
    assert update.salary_annual_usd_min == 100000.0
    assert update.salary_annual_usd_max == 125000.0
    assert update.salary_annual_usd_mid == 112500.0
    assert update.enrichment_version == CURRENT_ENRICHMENT_VERSION
    assert update.needs_llm_augmentation is False


def test_enrich_posting_preserves_structured_salary_and_flags_llm_candidates() -> None:
    structured = _posting(
        2,
        title="Operations Specialist",
        description_text=(
            "Coordinate cross-border logistics, vendor relationships, warehouse intake, "
            "carrier scheduling, and daily customs paperwork across regional hubs. "
            "Ignore £50,000 extracted text because structured salary wins."
        ),
        tags=[],
        salary_min=40000.0,
        salary_max=50000.0,
        salary_currency="EUR",
        salary_period="annual",
    )
    update = enrich_posting(structured, fx_rates={"USD": 1.0, "EUR": 1.10, "GBP": 1.25})
    assert update.salary_min == 40000.0
    assert update.salary_max == 50000.0
    assert update.salary_currency == "EUR"
    assert update.salary_source == "structured"
    assert update.salary_annual_usd_min == 44000.0
    assert update.salary_annual_usd_max == 55000.0
    assert update.salary_annual_usd_mid == 49500.0
    # Substantial description with role_family='other' and no extracted skills => queued for LLM.
    assert update.role_family == "other"
    assert update.skills == []
    assert update.needs_llm_augmentation is True

    # Short descriptions are not queued for LLM augmentation.
    short_other = _posting(3, title="Coordinator", description_text="Short note.", tags=[])
    assert enrich_posting(short_other).needs_llm_augmentation is False


def test_run_enrichment_cycle_paginates_batches_and_schedules_backlog_continuation(
    monkeypatch: MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 15, 3, 0, tzinfo=UTC)
    applied_batches: list[list[PostingEnrichmentUpdate]] = []
    finished: dict[str, Any] = {}
    after_ids: list[int] = []
    limits: list[int] = []

    async def fake_start(pool: Any, **kwargs: Any) -> int:
        _ = (pool, kwargs)
        return 11

    async def fake_schedule(pool: Any, job_key: str) -> AnalysisScheduleState | None:
        _ = (pool, job_key)
        return None

    async def fake_fx(pool: Any, **kwargs: Any) -> dict[str, float]:
        _ = (pool, kwargs)
        return {"USD": 1.0, "GBP": 1.25}

    pages = [
        [_posting(10), _posting(20)],
        [_posting(30), _posting(40)],
        [_posting(50)],
    ]

    async def fake_fetch(
        pool: Any, *, target_version: int, after_id: int = 0, limit: int = 200
    ) -> list[JobPostingForEnrichment]:
        _ = (pool, target_version)
        after_ids.append(after_id)
        limits.append(limit)
        return pages.pop(0) if pages else []

    async def fake_apply(pool: Any, updates: list[PostingEnrichmentUpdate]) -> int:
        _ = pool
        applied_batches.append(list(updates))
        return len(updates)

    async def fake_finish(pool: Any, **kwargs: Any) -> None:
        _ = pool
        finished.update(kwargs)

    monkeypatch.setattr(pipeline_mod, "try_start_analysis_run", fake_start)
    monkeypatch.setattr(pipeline_mod, "get_analysis_schedule", fake_schedule)
    monkeypatch.setattr(pipeline_mod, "load_or_refresh_fx_rates", fake_fx)
    monkeypatch.setattr(pipeline_mod, "fetch_postings_for_enrichment", fake_fetch)
    monkeypatch.setattr(pipeline_mod, "apply_posting_enrichments", fake_apply)
    monkeypatch.setattr(pipeline_mod, "finish_analysis_run", fake_finish)

    # Full batch_size=2 across max_batches=2 plus a non-empty confirm probe
    # signals more backlog => short continuation wait.
    result = asyncio.run(
        run_enrichment_cycle(
            None,  # type: ignore[arg-type]
            batch_size=2,
            max_batches=2,
            interval_seconds=3600.0,
            now_fn=lambda: now,
        )
    )
    assert result.status == "completed"
    assert result.batches_processed == 2
    assert result.rows_scanned == 4
    assert result.rows_updated == 4
    assert after_ids == [0, 20, 40]
    assert limits == [2, 2, 1]
    assert len(applied_batches) == 2
    assert result.next_run_at == now + timedelta(seconds=BACKLOG_CONTINUATION_SECONDS)
    assert finished["status"] == "completed"


def test_run_enrichment_cycle_skips_backlog_when_queue_exactly_filled(
    monkeypatch: MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 15, 3, 0, tzinfo=UTC)

    async def fake_start(pool: Any, **kwargs: Any) -> int:
        _ = (pool, kwargs)
        return 12

    async def fake_schedule(pool: Any, job_key: str) -> AnalysisScheduleState | None:
        _ = (pool, job_key)
        return None

    async def fake_fx(pool: Any, **kwargs: Any) -> dict[str, float]:
        _ = (pool, kwargs)
        return {"USD": 1.0}

    pages = [
        [_posting(10), _posting(20)],
        [_posting(30), _posting(40)],
    ]

    async def fake_fetch(
        pool: Any, *, target_version: int, after_id: int = 0, limit: int = 200
    ) -> list[JobPostingForEnrichment]:
        _ = (pool, target_version, after_id, limit)
        return pages.pop(0) if pages else []

    async def fake_apply(pool: Any, updates: list[PostingEnrichmentUpdate]) -> int:
        _ = pool
        return len(updates)

    async def fake_finish(pool: Any, **kwargs: Any) -> None:
        _ = (pool, kwargs)

    monkeypatch.setattr(pipeline_mod, "try_start_analysis_run", fake_start)
    monkeypatch.setattr(pipeline_mod, "get_analysis_schedule", fake_schedule)
    monkeypatch.setattr(pipeline_mod, "load_or_refresh_fx_rates", fake_fx)
    monkeypatch.setattr(pipeline_mod, "fetch_postings_for_enrichment", fake_fetch)
    monkeypatch.setattr(pipeline_mod, "apply_posting_enrichments", fake_apply)
    monkeypatch.setattr(pipeline_mod, "finish_analysis_run", fake_finish)

    # Rows exactly fill max_batches, but the empty confirm probe proves no
    # backlog => wait the full interval instead of 60 seconds.
    result = asyncio.run(
        run_enrichment_cycle(
            None,  # type: ignore[arg-type]
            batch_size=2,
            max_batches=2,
            interval_seconds=3600.0,
            now_fn=lambda: now,
        )
    )
    assert result.status == "completed"
    assert result.next_run_at == now + timedelta(seconds=3600.0)


def test_run_enrichment_cycle_handles_busy_lease_cancellation_and_backoff(
    monkeypatch: MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 15, 3, 0, tzinfo=UTC)
    finished_events: list[dict[str, Any]] = []

    async def busy_start(pool: Any, **kwargs: Any) -> int | None:
        _ = (pool, kwargs)
        return None

    monkeypatch.setattr(pipeline_mod, "try_start_analysis_run", busy_start)
    skipped = asyncio.run(run_enrichment_cycle(None, now_fn=lambda: now))  # type: ignore[arg-type]
    assert skipped.status == "skipped"

    async def ok_start(pool: Any, **kwargs: Any) -> int:
        _ = (pool, kwargs)
        return 22

    async def prev_failed_schedule(pool: Any, job_key: str) -> AnalysisScheduleState:
        _ = pool
        return AnalysisScheduleState(
            job_key=job_key,
            status="failed",
            next_run_at=now - timedelta(minutes=1),
            consecutive_failures=1,
        )

    async def fake_finish(pool: Any, **kwargs: Any) -> None:
        _ = pool
        finished_events.append(kwargs)

    async def boom_fx(pool: Any, **kwargs: Any) -> dict[str, float]:
        _ = (pool, kwargs)
        raise RuntimeError("db timeout")

    monkeypatch.setattr(pipeline_mod, "try_start_analysis_run", ok_start)
    monkeypatch.setattr(pipeline_mod, "get_analysis_schedule", prev_failed_schedule)
    monkeypatch.setattr(pipeline_mod, "load_or_refresh_fx_rates", boom_fx)
    monkeypatch.setattr(pipeline_mod, "finish_analysis_run", fake_finish)

    failed = asyncio.run(
        run_enrichment_cycle(
            None,  # type: ignore[arg-type]
            interval_seconds=3600.0,
            failure_retry_seconds=900.0,
            now_fn=lambda: now,
        )
    )
    assert failed.status == "failed"
    # 2nd consecutive failure => 900 * 2 = 1800s backoff.
    assert failed.next_run_at == now + timedelta(seconds=1800)
    assert finished_events[-1]["status"] == "failed"

    async def cancel_fx(pool: Any, **kwargs: Any) -> dict[str, float]:
        _ = (pool, kwargs)
        raise asyncio.CancelledError()

    monkeypatch.setattr(pipeline_mod, "load_or_refresh_fx_rates", cancel_fx)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_enrichment_cycle(None, now_fn=lambda: now))  # type: ignore[arg-type]
    assert finished_events[-1]["count_as_failure"] is False


def test_run_due_enrichment_respects_schedule_shortened_interval_and_force(
    monkeypatch: MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    runs: list[str] = []

    async def fake_cycle(pool: Any, **kwargs: Any) -> AnalysisRunResult:
        _ = (pool, kwargs)
        runs.append("ran")
        return AnalysisRunResult(
            run_id=1,
            job_key=ENRICH_JOB_KEY,
            status="completed",
            next_run_at=now + timedelta(hours=1),
        )

    async def fresh_schedule(pool: Any, job_key: str) -> AnalysisScheduleState:
        _ = pool
        return AnalysisScheduleState(
            job_key=job_key,
            status="idle",
            last_success_at=now - timedelta(minutes=20),
            next_run_at=now + timedelta(minutes=40),
        )

    monkeypatch.setattr(pipeline_mod, "run_enrichment_cycle", fake_cycle)
    monkeypatch.setattr(pipeline_mod, "get_analysis_schedule", fresh_schedule)

    res, wait = asyncio.run(
        run_due_enrichment(None, interval_seconds=3600.0, now_fn=lambda: now)  # type: ignore[arg-type]
    )
    assert res is None
    assert wait == pytest.approx(40 * 60.0)
    assert runs == []

    # Forced post-ingest wakeup runs immediately despite remaining cooldown.
    res_forced, wait_forced = asyncio.run(
        run_due_enrichment(
            None,  # type: ignore[arg-type]
            interval_seconds=3600.0,
            force=True,
            now_fn=lambda: now,
        )
    )
    assert res_forced is not None
    assert res_forced.status == "completed"
    assert wait_forced == pytest.approx(3600.0)
    assert runs == ["ran"]


def test_analysis_scheduler_wakes_early_on_trigger_now(monkeypatch: MonkeyPatch) -> None:
    calls: list[bool] = []
    rollup_forces: list[bool] = []
    first_done = asyncio.Event()
    second_done = asyncio.Event()

    async def fake_due(pool: Any, *, force: bool = False, **kwargs: Any) -> tuple[Any, float]:
        _ = (pool, kwargs)
        calls.append(force)
        if len(calls) == 1:
            first_done.set()
        elif len(calls) == 2:
            second_done.set()
        return None, 3600.0

    async def fake_due_rollups(
        pool: Any, *, force: bool = False, **kwargs: Any
    ) -> tuple[Any, float]:
        _ = (pool, kwargs)
        rollup_forces.append(force)
        return None, 3600.0

    monkeypatch.setattr(pipeline_mod, "run_due_enrichment", fake_due)
    monkeypatch.setattr(pipeline_mod, "run_due_rollups", fake_due_rollups)

    async def run() -> None:
        scheduler = MarketAnalysisScheduler(
            None,  # type: ignore[arg-type]
            enrich_interval_seconds=3600.0,
        )
        scheduler.start()
        await asyncio.wait_for(first_done.wait(), timeout=2.0)
        scheduler.trigger_now()
        await asyncio.wait_for(second_done.wait(), timeout=2.0)
        await scheduler.stop()
        assert scheduler.running is False

    asyncio.run(run())
    assert calls[:2] == [False, True]
    assert rollup_forces[:2] == [False, False]


def test_analysis_scheduler_forces_rollups_after_enrichment_updates(
    monkeypatch: MonkeyPatch,
) -> None:
    rollup_calls: list[bool] = []

    async def fake_due_with_updates(pool: Any, **kwargs: Any) -> tuple[AnalysisRunResult, float]:
        _ = (pool, kwargs)
        return (
            AnalysisRunResult(
                run_id=1,
                job_key=ENRICH_JOB_KEY,
                status="completed",
                rows_scanned=10,
                rows_updated=10,
                batches_processed=1,
            ),
            3600.0,
        )

    async def fake_due_rollups(
        pool: Any, *, force: bool = False, **kwargs: Any
    ) -> tuple[Any, float]:
        _ = (pool, kwargs)
        rollup_calls.append(force)
        return None, 7200.0

    monkeypatch.setattr(pipeline_mod, "run_due_enrichment", fake_due_with_updates)
    monkeypatch.setattr(pipeline_mod, "run_due_rollups", fake_due_rollups)

    async def run() -> None:
        scheduler = MarketAnalysisScheduler(None, enrich_interval_seconds=3600.0)  # type: ignore[arg-type]
        _res, wait_seconds = await scheduler._run_cycle(force=False)
        assert wait_seconds == pytest.approx(3600.0)

    asyncio.run(run())
    assert rollup_calls == [True]


def test_ingestion_scheduler_triggers_callback_only_when_postings_upserted(
    monkeypatch: MonkeyPatch,
) -> None:
    triggers: list[str] = []

    async def fake_due_with_upserts(
        pool: Any, adapters: Any, **kwargs: Any
    ) -> tuple[list[Any], float]:
        _ = (pool, adapters, kwargs)
        return [
            IngestionRunResult(
                source="arbeitnow",
                source_key="arbeitnow_uk",
                status="completed",
                jobs_upserted=5,
            )
        ], 3600.0

    async def fake_due_without_upserts(
        pool: Any, adapters: Any, **kwargs: Any
    ) -> tuple[list[Any], float]:
        _ = (pool, adapters, kwargs)
        return [
            IngestionRunResult(
                source="arbeitnow",
                source_key="arbeitnow_uk",
                status="completed",
                jobs_upserted=0,
            )
        ], 3600.0

    async def run() -> None:
        scheduler = JobIngestionScheduler(
            None,  # type: ignore[arg-type]
            [],
            interval_seconds=3600.0,
            on_postings_upserted=lambda: triggers.append("woke"),
        )
        monkeypatch.setattr(ingest_mod, "ingest_due_sources", fake_due_without_upserts)
        await scheduler._run_cycle()
        assert triggers == []

        monkeypatch.setattr(ingest_mod, "ingest_due_sources", fake_due_with_upserts)
        await scheduler._run_cycle()
        assert triggers == ["woke"]

    asyncio.run(run())

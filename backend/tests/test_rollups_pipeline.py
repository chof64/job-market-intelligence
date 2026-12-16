"""Unit tests for rollup computation logic, hiring outlook, and cron runner."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from pytest import MonkeyPatch

import data.rollups.pipeline as rollups_pipeline
from data.rollups.compute import (
    build_employer_stat_records,
    build_skill_pair_records,
    build_skill_stat_records,
    build_snapshot_records,
    compute_hiring_outlook,
    confidence_from_sample_size,
)
from data.rollups.pipeline import ROLLUPS_JOB_KEY, run_due_rollups, run_rollups_cycle
from schemas.analysis import AnalysisRunResult, AnalysisScheduleState


def test_confidence_and_hiring_outlook_classifications() -> None:
    assert confidence_from_sample_size(30) == "High"
    assert confidence_from_sample_size(10) == "Medium"
    assert confidence_from_sample_size(9) == "Low"

    outlook_low, reason_low = compute_hiring_outlook(
        active_postings=3,
        unique_employers=3,
        seniority_counts={"senior": 3},
        median_days_open=15.0,
    )
    assert outlook_low == "insufficient_data"
    assert "3 active postings" in reason_low

    outlook_fav, _ = compute_hiring_outlook(
        active_postings=20,
        unique_employers=6,
        seniority_counts={"entry": 8, "mid": 10, "senior": 2},
        median_days_open=4.0,
    )
    assert outlook_fav == "favourable"

    outlook_comp, _ = compute_hiring_outlook(
        active_postings=25,
        unique_employers=18,
        seniority_counts={"mid": 15, "senior": 10},
        median_days_open=12.0,
    )
    assert outlook_comp == "competitive"

    outlook_hard, reason_hard = compute_hiring_outlook(
        active_postings=30,
        unique_employers=24,
        seniority_counts={"mid": 5, "senior": 18, "lead": 7},
        median_days_open=25.0,
    )
    assert outlook_hard == "hard_to_fill"
    assert "24 employers" in reason_hard
    assert "83% senior/lead" in reason_hard

    # Under a 14-day active TTL, hard_to_fill remains reachable when seniority,
    # employer breadth, and median_days_open >= 8 days align.
    outlook_hard_14d, _ = compute_hiring_outlook(
        active_postings=25,
        unique_employers=18,
        seniority_counts={"mid": 6, "senior": 14, "lead": 5},
        median_days_open=9.5,
    )
    assert outlook_hard_14d == "hard_to_fill"


def test_build_rollup_records_enforces_sample_thresholds_and_math() -> None:
    snap_date = date(2026, 12, 15)
    raw_snapshots = [
        # Below min_salary_sample=5 -> salary percentiles must be suppressed.
        (
            "GB",
            "backend_engineering",
            20,
            6,
            18,
            2,
            14,
            5,
            10,
            4,
            1,
            0,
            2,
            6,
            10,
            2,
            0,
            0,
            3,
            90000.0,
            110000.0,
            130000.0,
            12.5,
        ),
        # Above min_salary_sample=5 -> salary percentiles kept.
        (
            "ALL",
            "ALL",
            50,
            15,
            45,
            5,
            30,
            20,
            20,
            10,
            0,
            0,
            5,
            15,
            20,
            10,
            0,
            0,
            12,
            95000.0,
            115000.0,
            140000.0,
            10.0,
            7,
        ),
    ]
    snaps = build_snapshot_records(raw_snapshots, snapshot_date=snap_date, min_salary_sample=5)
    assert len(snaps) == 2
    gb_be = snaps[0]
    assert gb_be.salary_disclosed_count == 3
    assert gb_be.salary_disclosure_rate == 0.15
    assert gb_be.salary_usd_median is None
    assert snaps[1].salary_usd_median == 115000.0
    assert snaps[1].salary_extracted_count == 7

    slice_totals = {(s.country_code, s.role_family): s.active_postings for s in snaps}
    raw_skills = [
        # prev_7d=4 >= 3 => +50% trend; salary_sample=6 >= 5 => median kept.
        ("GB", "backend_engineering", "Python", 16, 6, 4, 4, 6, 100000.0, 120000.0, 140000.0),
        # prev_7d=1 < 3 => trend_delta_pct=None; salary_sample=2 < 5 => median suppressed.
        ("GB", "backend_engineering", "Docker", 10, 4, 1, 5, 2, 95000.0, 105000.0, 115000.0),
    ]
    skills = build_skill_stat_records(raw_skills, slice_totals=slice_totals, min_salary_sample=5)
    by_skill = {s.skill: s for s in skills}
    assert by_skill["Python"].skill_category == "language"
    assert by_skill["Python"].share_of_postings == 0.8
    assert by_skill["Python"].trend_delta_pct == 50.0
    assert by_skill["Python"].salary_usd_median == 120000.0
    assert by_skill["Docker"].skill_category == "cloud_infra"
    assert by_skill["Docker"].trend_delta_pct is None
    assert by_skill["Docker"].salary_usd_median is None

    skill_counts = {(s.country_code, s.role_family, s.skill): s.posting_count for s in skills}
    pairs = build_skill_pair_records(
        [
            ("GB", "backend_engineering", "Docker", "Python", 8),
            # Preserve Postgres locale collation order (e.g. 'pytest' < 'Python' in en_US.UTF-8).
            ("GB", "backend_engineering", "pytest", "Python", 4),
            # Self-pairs must be skipped.
            ("GB", "backend_engineering", "Python", "Python", 4),
        ],
        skill_counts=skill_counts,
    )
    assert len(pairs) == 2
    # union = 10 + 16 - 8 = 18; jaccard = 8/18 = 0.4444
    assert pairs[0].jaccard_similarity == pytest.approx(8 / 18, abs=1e-4)
    assert pairs[0].prob_b_given_a == pytest.approx(8 / 10, abs=1e-4)
    assert pairs[0].prob_a_given_b == pytest.approx(8 / 16, abs=1e-4)
    assert (pairs[1].skill_a, pairs[1].skill_b) == ("pytest", "Python")

    employers = build_employer_stat_records(
        [("GB", "backend_engineering", "Acme", 4, 3, 2, 3, ["Python", "Docker"])],
        slice_totals=slice_totals,
    )
    assert employers[0].share_of_slice == 0.2
    assert employers[0].remote_share == 0.5
    assert employers[0].salary_disclosure_rate == 0.75


def test_run_rollups_cycle_completed_skipped_backoff_and_cancelled(
    monkeypatch: MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
    finished: list[dict[str, Any]] = []

    async def busy_start(pool: Any, **kwargs: Any) -> int | None:
        _ = (pool, kwargs)
        return None

    monkeypatch.setattr(rollups_pipeline, "try_start_analysis_run", busy_start)
    skipped = asyncio.run(run_rollups_cycle(None, now_fn=lambda: now))  # type: ignore[arg-type]
    assert skipped.status == "skipped"

    async def ok_start(pool: Any, **kwargs: Any) -> int:
        _ = (pool, kwargs)
        return 33

    async def no_schedule(pool: Any, job_key: str) -> AnalysisScheduleState | None:
        _ = (pool, job_key)
        return None

    async def fake_expire(pool: Any, *, stale_days: int) -> int:
        _ = (pool, stale_days)
        return 2

    async def empty_rows(pool: Any, **kwargs: Any) -> list[Any]:
        _ = (pool, kwargs)
        return []

    persisted_dates: list[date | None] = []

    async def fake_persist(pool: Any, **kwargs: Any) -> int:
        _ = pool
        persisted_dates.append(kwargs.get("snapshot_date"))
        return 0

    async def fake_finish(pool: Any, **kwargs: Any) -> None:
        _ = pool
        finished.append(kwargs)

    monkeypatch.setattr(rollups_pipeline, "try_start_analysis_run", ok_start)
    monkeypatch.setattr(rollups_pipeline, "get_analysis_schedule", no_schedule)
    monkeypatch.setattr(rollups_pipeline, "expire_stale_postings", fake_expire)
    monkeypatch.setattr(rollups_pipeline, "query_snapshot_aggregates", empty_rows)
    monkeypatch.setattr(rollups_pipeline, "query_skill_aggregates", empty_rows)
    monkeypatch.setattr(rollups_pipeline, "query_skill_pair_aggregates", empty_rows)
    monkeypatch.setattr(rollups_pipeline, "query_employer_aggregates", empty_rows)
    monkeypatch.setattr(rollups_pipeline, "query_slice_attributions", empty_rows)
    monkeypatch.setattr(rollups_pipeline, "persist_market_rollups", fake_persist)
    monkeypatch.setattr(rollups_pipeline, "finish_analysis_run", fake_finish)

    done = asyncio.run(
        run_rollups_cycle(None, interval_seconds=86400.0, now_fn=lambda: now)  # type: ignore[arg-type]
    )
    assert done.status == "completed"
    assert done.rows_updated == 2
    assert done.next_run_at == now + timedelta(hours=24)
    assert persisted_dates == [date(2026, 12, 15)]

    async def fail_expire(pool: Any, *, stale_days: int) -> int:
        _ = (pool, stale_days)
        raise RuntimeError("deadlock")

    monkeypatch.setattr(rollups_pipeline, "expire_stale_postings", fail_expire)
    failed = asyncio.run(
        run_rollups_cycle(
            None,  # type: ignore[arg-type]
            interval_seconds=86400.0,
            failure_retry_seconds=900.0,
            now_fn=lambda: now,
        )
    )
    assert failed.status == "failed"
    assert failed.next_run_at == now + timedelta(seconds=900)

    async def cancel_expire(pool: Any, *, stale_days: int) -> int:
        _ = (pool, stale_days)
        raise asyncio.CancelledError()

    monkeypatch.setattr(rollups_pipeline, "expire_stale_postings", cancel_expire)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_rollups_cycle(None, now_fn=lambda: now))  # type: ignore[arg-type]
    assert finished[-1]["count_as_failure"] is False


def test_run_due_rollups_respects_schedule_and_force(monkeypatch: MonkeyPatch) -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    calls: list[str] = []

    async def fresh_schedule(pool: Any, job_key: str) -> AnalysisScheduleState:
        _ = pool
        return AnalysisScheduleState(
            job_key=job_key,
            status="idle",
            last_success_at=now - timedelta(hours=2),
            next_run_at=now + timedelta(hours=22),
        )

    async def fake_cycle(pool: Any, **kwargs: Any) -> AnalysisRunResult:
        _ = (pool, kwargs)
        calls.append("ran")
        return AnalysisRunResult(
            run_id=5,
            job_key=ROLLUPS_JOB_KEY,
            status="completed",
            next_run_at=now + timedelta(hours=24),
        )

    monkeypatch.setattr(rollups_pipeline, "get_analysis_schedule", fresh_schedule)
    monkeypatch.setattr(rollups_pipeline, "run_rollups_cycle", fake_cycle)

    res, wait = asyncio.run(
        run_due_rollups(None, interval_seconds=86400.0, now_fn=lambda: now)  # type: ignore[arg-type]
    )
    assert res is None
    assert wait == pytest.approx(22 * 3600.0)
    assert calls == []

    forced, wait_forced = asyncio.run(
        run_due_rollups(None, interval_seconds=86400.0, force=True, now_fn=lambda: now)  # type: ignore[arg-type]
    )
    assert forced is not None and forced.status == "completed"
    assert wait_forced == pytest.approx(86400.0)
    assert calls == ["ran"]

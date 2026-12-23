"""Unit tests for the shared Postgres sliding-window budgets."""

import asyncio

import pytest

from db.budgets import SlidingWindowBudget
from tests.test_db_chat import FakeCursor, FakePool


def _budget(pool: FakePool, **overrides: object) -> SlidingWindowBudget:
    """Build a chat budget with deterministic (never-prune) sampling by default."""
    options: dict[str, object] = {
        "table": "chat_rate_hits",
        "key": "1.2.3.4",
        "limit": 30,
        "global_prune_probability": 0.0,
    }
    options.update(overrides)
    return SlidingWindowBudget(pool, **options)  # type: ignore[arg-type]


def test_acquire_counts_multiple_units_against_limit() -> None:
    allowed = FakePool(FakeCursor(fetchone_results=[(28,)]))
    assert asyncio.run(_budget(allowed, limit=30).acquire(units=2)) is None

    denied = FakePool(FakeCursor(fetchone_results=[(29,), (7.5,)]))
    assert asyncio.run(_budget(denied, limit=30).acquire(units=2)) == 7.5


def test_remaining_counts_current_window() -> None:
    pool = FakePool(FakeCursor(fetchone_results=[(27,)]))

    assert asyncio.run(_budget(pool, limit=30).remaining()) == 3


def test_unknown_table_rejected() -> None:
    with pytest.raises(ValueError, match="Unknown budget table"):
        _budget(FakePool(), table="users")


def test_global_prune_runs_when_sampled() -> None:
    pool = FakePool(FakeCursor(fetchone_results=[(0,)]))
    budget = _budget(pool, limit=30, global_prune_probability=1.0)

    assert asyncio.run(budget.acquire()) is None

    prunes = [
        sql
        for sql, _ in pool.cursor.executed
        if sql.startswith("DELETE FROM chat_rate_hits WHERE hit_at <=")
    ]
    assert len(prunes) == 1


def test_global_prune_skipped_when_not_sampled() -> None:
    pool = FakePool(FakeCursor(fetchone_results=[(0,)]))

    assert asyncio.run(_budget(pool, limit=30).acquire()) is None

    assert not any("WHERE hit_at <=" in sql for sql, _ in pool.cursor.executed)


def test_acquire_succeeds_when_global_prune_fails() -> None:
    cursor = FakeCursor(
        fetchone_results=[(0,)],
        execute_side_effects=[None, None, None, None, RuntimeError("prune locked")],
    )
    pool = FakePool(cursor)
    budget = _budget(pool, limit=30, global_prune_probability=1.0)

    # Lock, per-key prune, count, insert, then the failing global prune.
    assert asyncio.run(budget.acquire()) is None
    assert len(pool.cursor.executed) == 5

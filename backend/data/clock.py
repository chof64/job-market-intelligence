"""Shared UTC clock and persisted schedule helpers for background jobs."""

from datetime import UTC, datetime, timedelta


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(tz=UTC)


def ensure_utc(value: datetime) -> datetime:
    """Return value as UTC, assuming UTC when naive."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def remaining_schedule_wait_seconds(
    *,
    status: str,
    next_run_at: datetime,
    last_success_at: datetime | None,
    interval_seconds: float,
    now: datetime,
    min_sleep_seconds: float = 1.0,
) -> float | None:
    """Return seconds to wait if a persisted schedule is not yet due, else None.

    Honors a shortened interval when a job is idle so lowering an env interval
    takes effect immediately after restart.
    """
    due_at = ensure_utc(next_run_at)
    if status == "idle" and last_success_at is not None:
        interval_due_at = ensure_utc(last_success_at) + timedelta(seconds=interval_seconds)
        due_at = min(due_at, interval_due_at)

    remaining = (due_at - ensure_utc(now)).total_seconds()
    if remaining > 0:
        return max(min_sleep_seconds, remaining)
    return None

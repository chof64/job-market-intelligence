"""Async Postgres connection pool for app queries."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import ParamSpec, TypeVar

import psycopg
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout

logger = logging.getLogger(__name__)

P = ParamSpec("P")
T = TypeVar("T")

# Retry policy for transient DB outages (e.g. a split-second Postgres
# restart). Delays back off exponentially: 0.5s, 1.0s.
DB_RETRY_ATTEMPTS = 3
DB_RETRY_BASE_DELAY_SECONDS = 0.5


def is_transient_db_error(exc: BaseException) -> bool:
    """Return whether a DB error is worth retrying (lost connection, restart).

    Covers AdminShutdown / ConnectionFailure / ConnectionTimeout, which all
    derive from OperationalError. Query errors (UniqueViolation, etc.),
    cancellations, and pool state errors are never transient: PoolTimeout
    already waited out the checkout budget, and PoolClosed (shutdown) will
    never recover by waiting.
    """
    return isinstance(exc, psycopg.OperationalError) and not isinstance(
        exc, (PoolTimeout, PoolClosed)
    )


def with_db_retry(
    *,
    attempts: int | None = None,
    base_delay_seconds: float | None = None,
    operation: str | None = None,
) -> Callable[[Callable[P, Awaitable[T]]], Callable[P, Awaitable[T]]]:
    """Decorate an async DB function to retry transient connection errors.

    Only for coroutine functions returning an awaitable (not async
    generators such as the checkpointer's alist, whose lazy body would
    escape the retry). Retried operations must be idempotent: reads, or
    writes expressed as upserts on deterministic keys.
    """

    def decorator(func: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
        @wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            max_attempts = DB_RETRY_ATTEMPTS if attempts is None else attempts
            delay = (
                DB_RETRY_BASE_DELAY_SECONDS if base_delay_seconds is None else base_delay_seconds
            )
            name = operation or func.__name__
            for attempt in range(1, max_attempts + 1):
                try:
                    return await func(*args, **kwargs)
                except psycopg.Error as exc:
                    if not is_transient_db_error(exc) or attempt >= max_attempts:
                        raise
                    wait = delay * (2 ** (attempt - 1))
                    logger.warning(
                        "%s hit transient DB error (%s); retrying in %.1fs (attempt %d/%d)",
                        name,
                        exc,
                        wait,
                        attempt + 1,
                        max_attempts,
                    )
                    await asyncio.sleep(wait)
            raise AssertionError("unreachable")

        return wrapper

    return decorator


def create_pool(
    conninfo: str,
    *,
    min_size: int = 1,
    max_size: int = 10,
    timeout: float = 10.0,
    autocommit: bool = False,
) -> AsyncConnectionPool:
    """Create a closed pool; the lifespan opens it once the app is ready."""
    return AsyncConnectionPool(
        conninfo,
        min_size=min_size,
        max_size=max_size,
        timeout=timeout,
        open=False,
        # Server-side prepares break on transaction-mode poolers (e.g. Supabase
        # pooler URLs), where each query can land on another server connection.
        kwargs={"prepare_threshold": 0, "autocommit": autocommit},
    )


async def check_connection(pool: AsyncConnectionPool) -> None:
    """Run SELECT 1 to verify the pool can reach Postgres."""
    async with pool.connection() as conn:
        await conn.execute("SELECT 1")

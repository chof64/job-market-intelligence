"""Async Postgres connection pool for app queries."""

from psycopg_pool import AsyncConnectionPool


def create_pool(
    conninfo: str,
    *,
    min_size: int = 1,
    max_size: int = 10,
    timeout: float = 10.0,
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
        kwargs={"prepare_threshold": 0},
    )


async def check_connection(pool: AsyncConnectionPool) -> None:
    """Run SELECT 1 to verify the pool can reach Postgres."""
    async with pool.connection() as conn:
        await conn.execute("SELECT 1")

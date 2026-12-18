"""CLI entrypoint for running one lifecycle sweep and market rollups refresh.

Usage:
    cd backend && uv run python -m data.rollups
"""

import asyncio
import logging
import sys

from api.config import Settings
from data.rollups.pipeline import run_rollups_cycle
from db.analysis import ensure_analysis_schema
from db.jobs import ensure_jobs_schema
from db.pool import check_connection, create_pool
from db.rollups import ensure_rollups_schema

logger = logging.getLogger(__name__)


async def _main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = Settings()
    if not settings.database_configured:
        logger.error("No database configured; cannot run market rollups.")
        return 1

    direct_url = settings.resolved_database_url
    pooled_url = settings.resolved_pooled_database_url
    pool = create_pool(
        pooled_url,
        min_size=settings.database_pool_min_size,
        max_size=settings.database_pool_max_size,
    )
    await pool.open()
    try:
        await check_connection(pool)
        if direct_url == pooled_url:
            await ensure_jobs_schema(pool)
            await ensure_analysis_schema(pool)
            await ensure_rollups_schema(pool)
        else:
            # DDL bypasses the server-side pooler; the work below uses pooled ops.
            migration_pool = create_pool(direct_url, min_size=1, max_size=1)
            await migration_pool.open()
            try:
                await ensure_jobs_schema(migration_pool)
                await ensure_analysis_schema(migration_pool)
                await ensure_rollups_schema(migration_pool)
            finally:
                await migration_pool.close()
        result = await run_rollups_cycle(
            pool,
            interval_seconds=settings.analysis_rollup_interval_hours * 3600.0,
            stale_posting_days=settings.analysis_stale_posting_days,
            min_salary_sample=settings.analysis_min_salary_sample,
            min_skill_pair_count=settings.analysis_min_skill_pair_count,
        )
        logger.info("Rollups CLI result: %s", result.model_dump_json())
        return 0 if result.status in {"completed", "skipped"} else 1
    finally:
        await pool.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))

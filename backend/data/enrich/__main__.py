"""CLI entrypoint for running one deterministic enrichment backfill cycle.

Usage:
    cd backend && uv run python -m data.enrich
"""

import asyncio
import logging
import sys

from api.config import Settings
from data.enrich.pipeline import run_enrichment_cycle
from data.http import JobBoardHttpClient
from db.analysis import ensure_analysis_schema
from db.jobs import ensure_jobs_schema
from db.pool import check_connection, create_pool

logger = logging.getLogger(__name__)


async def _main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = Settings()
    if not settings.database_configured:
        logger.error("No database configured; cannot run enrichment backfill.")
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
        else:
            # DDL bypasses the server-side pooler; the work below uses pooled ops.
            migration_pool = create_pool(direct_url, min_size=1, max_size=1)
            await migration_pool.open()
            try:
                await ensure_jobs_schema(migration_pool)
                await ensure_analysis_schema(migration_pool)
            finally:
                await migration_pool.close()
        async with JobBoardHttpClient(
            timeout_seconds=settings.ingest_timeout_seconds,
            max_retries=settings.ingest_max_retries,
        ) as http_client:
            result = await run_enrichment_cycle(
                pool,
                batch_size=settings.analysis_enrich_batch_size,
                max_batches=settings.analysis_enrich_max_batches,
                interval_seconds=settings.analysis_enrich_interval_hours * 3600.0,
                fx_refresh_enabled=settings.analysis_fx_refresh_enabled,
                fx_refresh_hours=settings.analysis_fx_refresh_hours,
                http_client=http_client,
            )
        logger.info("Enrichment CLI result: %s", result.model_dump_json())
        return 0 if result.status in {"completed", "skipped"} else 1
    finally:
        await pool.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))

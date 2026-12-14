"""Postgres connector: connection pool, job storage, and LangGraph checkpointer."""

from db.jobs import (
    deduplicate_batch,
    ensure_jobs_schema,
    finish_ingestion_run,
    get_ingestion_schedule,
    merge_postings,
    try_start_ingestion_run,
    upsert_job_postings,
)
from db.lifespan import Database, database_lifespan
from db.pool import check_connection, create_pool

__all__ = [
    "Database",
    "check_connection",
    "create_pool",
    "database_lifespan",
    "deduplicate_batch",
    "ensure_jobs_schema",
    "finish_ingestion_run",
    "get_ingestion_schedule",
    "merge_postings",
    "try_start_ingestion_run",
    "upsert_job_postings",
]

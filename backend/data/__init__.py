"""Job-board ingestion pipeline: adapters, normalization, and 24h scheduling."""

from data.http import JobBoardHttpClient, JobBoardHttpError
from data.ingest import (
    JobIngestionScheduler,
    build_ingestion_scheduler,
    ingest_due_sources,
    ingest_source,
)
from data.sources import (
    ArbeitnowAdapter,
    FetchOptions,
    JobSourceAdapter,
    build_default_adapters,
)

__all__ = [
    "ArbeitnowAdapter",
    "FetchOptions",
    "JobBoardHttpClient",
    "JobBoardHttpError",
    "JobIngestionScheduler",
    "JobSourceAdapter",
    "build_default_adapters",
    "build_ingestion_scheduler",
    "ingest_due_sources",
    "ingest_source",
]

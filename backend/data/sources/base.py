"""Modular job-board source adapter protocol and shared fetch options."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from schemas.jobs import NormalizedJobPosting, SourceDescriptor


@dataclass(frozen=True)
class FetchOptions:
    """Controls bounded pagination, politeness delay, and incremental cutoffs."""

    max_pages: int = 10
    since: datetime | None = None
    page_delay_seconds: float = 1.0

    def __post_init__(self) -> None:
        if self.since is not None:
            normalized = (
                self.since.replace(tzinfo=UTC)
                if self.since.tzinfo is None
                else self.since.astimezone(UTC)
            )
            object.__setattr__(self, "since", normalized)


class JobSourceAdapter(Protocol):
    """Contract implemented by every job-board and ATS source adapter.

    New sources (e.g. Arbeitnow regional domains, Ashby, Greenhouse, Lever,
    Recruitee, SmartRecruiters, Workable) implement this protocol and yield
    normalized batches page by page so ingestion streams into Postgres cleanly.
    """

    @property
    def descriptor(self) -> SourceDescriptor:
        """Return static metadata and attribution info for this feed."""
        ...

    def iter_batches(
        self,
        options: FetchOptions,
    ) -> AsyncIterator[list[NormalizedJobPosting]]:
        """Yield normalized posting batches from this source."""
        ...

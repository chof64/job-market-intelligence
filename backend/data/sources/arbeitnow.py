"""Arbeitnow public job-board API adapter (reusable across regional domains)."""

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError

from data.http import JobBoardHttpClient, JobBoardHttpError
from data.normalize import (
    compute_posting_fingerprint,
    html_to_text,
    normalize_employment_type,
    normalize_seniority,
    normalize_work_mode,
    parse_unix_timestamp,
)
from data.sources.base import FetchOptions
from schemas.jobs import NormalizedJobPosting, SourceDescriptor, SourceRef

logger = logging.getLogger(__name__)


def _string_list(value: Any) -> list[str]:
    """Extract a clean list of non-empty strings from a raw JSON field."""
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def parse_arbeitnow_posting(
    raw: Mapping[str, Any],
    descriptor: SourceDescriptor,
    *,
    default_country: str | None = None,
) -> NormalizedJobPosting | None:
    """Translate one raw Arbeitnow API item into a NormalizedJobPosting.

    Returns None when required identity fields (slug, title, company_name, url)
    are missing so a single malformed record never aborts an entire page.
    """
    slug = raw.get("slug")
    title = raw.get("title")
    company_name = raw.get("company_name")
    url = raw.get("url")

    if not all(isinstance(v, str) and v.strip() for v in (slug, title, company_name, url)):
        logger.debug(
            "Skipping malformed Arbeitnow item on %s: missing required fields",
            descriptor.source_key,
        )
        return None

    clean_slug = slug.strip()
    clean_title = title.strip()
    clean_company = company_name.strip()
    clean_url = url.strip()

    raw_description = raw.get("description")
    description_text = html_to_text(raw_description if isinstance(raw_description, str) else "")

    raw_location = raw.get("location")
    location = (
        raw_location.strip() if isinstance(raw_location, str) and raw_location.strip() else None
    )

    job_types = _string_list(raw.get("job_types"))
    tags = _string_list(raw.get("tags"))
    raw_remote = raw.get("remote")
    remote_flag = raw_remote if isinstance(raw_remote, bool) else None

    work_mode = normalize_work_mode(remote=remote_flag, labels=job_types)
    employment_type = normalize_employment_type(job_types)
    seniority = normalize_seniority(job_types, title=clean_title)
    posted_at = parse_unix_timestamp(raw.get("created_at"))

    fingerprint = compute_posting_fingerprint(
        company_name=clean_company,
        title=clean_title,
        location=location,
        work_mode=work_mode,
        description_text=description_text,
    )

    source_ref = SourceRef(
        source=descriptor.source,
        source_key=descriptor.source_key,
        external_id=clean_slug,
        url=clean_url,
        attribution_url=descriptor.attribution_url,
    )

    # Keep raw_metadata lean (no raw HTML) while retaining source-native labels.
    raw_metadata: dict[str, Any] = {}
    if job_types:
        raw_metadata["job_types"] = job_types
    if remote_flag is not None:
        raw_metadata["remote"] = remote_flag

    try:
        return NormalizedJobPosting(
            source=descriptor.source,
            source_key=descriptor.source_key,
            external_id=clean_slug,
            fingerprint=fingerprint,
            title=clean_title,
            company_name=clean_company,
            description_text=description_text,
            url=clean_url,
            location=location,
            country_code=default_country,
            work_mode=work_mode,
            employment_type=employment_type,
            seniority=seniority,
            tags=tags,
            skills=[],
            posted_at=posted_at,
            source_refs={descriptor.source_key: source_ref},
            raw_metadata=raw_metadata,
        )
    except ValidationError as exc:
        logger.warning(
            "Skipping invalid Arbeitnow item %r on %s: %s",
            clean_slug,
            descriptor.source_key,
            exc.errors(include_url=False),
        )
        return None


@dataclass
class ArbeitnowAdapter:
    """Adapter for Arbeitnow's paginated public job-board API.

    Parameterized by base_url and country metadata so the same adapter serves
    arbeitnow.com, arbeitnow.co.uk, and future regional domains (.fr, .ch, .nl).
    """

    source_key: str
    base_url: str
    display_name: str
    attribution_url: str
    http_client: JobBoardHttpClient
    default_country: str | None = None

    @property
    def descriptor(self) -> SourceDescriptor:
        return SourceDescriptor(
            source="arbeitnow",
            source_key=self.source_key,
            display_name=self.display_name,
            attribution_url=self.attribution_url,
            supports_incremental=True,
        )

    async def iter_batches(
        self,
        options: FetchOptions,
    ) -> AsyncIterator[list[NormalizedJobPosting]]:
        """Stream normalized pages following links.next until capped or caught up."""
        desc = self.descriptor
        base_origin = self._origin(self.base_url)
        next_url: str | None = self.base_url
        visited_urls: set[str] = set()
        pages_fetched = 0

        while next_url and pages_fetched < options.max_pages:
            if next_url in visited_urls:
                logger.warning(
                    "Stopping %s pagination: repeated next URL %s",
                    self.source_key,
                    next_url,
                )
                break
            visited_urls.add(next_url)

            if pages_fetched > 0 and options.page_delay_seconds > 0:
                await asyncio.sleep(options.page_delay_seconds)

            payload = await self.http_client.get_json(next_url)
            pages_fetched += 1

            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                raise JobBoardHttpError(
                    f"Arbeitnow response from {next_url} had an unexpected shape.",
                    url=next_url,
                )

            raw_items = payload["data"]
            if not raw_items:
                break

            batch: list[NormalizedJobPosting] = []
            reached_cutoff = False

            for item in raw_items:
                if not isinstance(item, Mapping):
                    continue
                posting = parse_arbeitnow_posting(
                    item,
                    desc,
                    default_country=self.default_country,
                )
                if posting is None:
                    continue
                # Arbeitnow returns jobs ordered newest-first by created_at.
                if (
                    options.since is not None
                    and posting.posted_at is not None
                    and posting.posted_at < options.since
                ):
                    reached_cutoff = True
                    continue
                batch.append(posting)

            if batch:
                yield batch

            if reached_cutoff:
                break

            links = payload.get("links")
            raw_next = links.get("next") if isinstance(links, Mapping) else None
            candidate = raw_next.strip() if isinstance(raw_next, str) and raw_next.strip() else None
            # Guard against SSRF: only follow pagination links on the same API host/scheme.
            if candidate is not None and self._origin(candidate) != base_origin:
                raise JobBoardHttpError(
                    f"Arbeitnow pagination URL {candidate} does not match origin of {self.base_url}.",
                    url=candidate,
                )
            next_url = candidate

    @staticmethod
    def _origin(url: str) -> tuple[str, str]:
        parsed = urlparse(url)
        return parsed.scheme.lower(), parsed.netloc.lower()

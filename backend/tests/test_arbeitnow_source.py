"""Unit tests for the Arbeitnow adapter, shared HTTP client, and source registry."""

import asyncio
from datetime import UTC, datetime

import httpx2
import pytest

from data.http import JobBoardHttpClient, JobBoardHttpError
from data.sources import (
    ArbeitnowAdapter,
    FetchOptions,
    build_default_adapters,
    parse_arbeitnow_posting,
)
from schemas.jobs import SourceDescriptor

COM_DESCRIPTOR = SourceDescriptor(
    source="arbeitnow",
    source_key="arbeitnow_com",
    display_name="Arbeitnow (.com)",
    attribution_url="https://www.arbeitnow.com",
    supports_incremental=True,
)


def _http_client(handler, **kwargs) -> JobBoardHttpClient:
    transport = httpx2.MockTransport(handler)
    client = httpx2.AsyncClient(transport=transport)
    kwargs.setdefault("retry_backoff_seconds", (0.0, 0.0))
    return JobBoardHttpClient(http_client=client, **kwargs)


def test_parse_arbeitnow_posting_normalizes_fields_and_leaves_skills_empty() -> None:
    raw = {
        "slug": "senior-backend-engineer-berlin-101",
        "company_name": "Acme GmbH",
        "title": "Senior Backend Engineer (m/w/d)",
        "description": "<h2>Role</h2><p>Build <b>Python</b> services.</p>",
        "remote": True,
        "url": "https://www.arbeitnow.com/jobs/companies/acme/senior-backend-engineer-berlin-101",
        "tags": ["Backend", "Software Development", "backend"],
        "job_types": ["Full-Time", "berufserfahren"],
        "location": "Berlin",
        "created_at": 1797233441,
    }

    posting = parse_arbeitnow_posting(raw, COM_DESCRIPTOR)
    assert posting is not None
    assert posting.source == "arbeitnow"
    assert posting.source_key == "arbeitnow_com"
    assert posting.external_id == "senior-backend-engineer-berlin-101"
    assert posting.description_text == "Role\n\nBuild Python services."
    assert posting.work_mode == "remote"
    assert posting.employment_type == "full_time"
    assert posting.seniority == "senior"
    assert posting.tags == ["Backend", "Software Development"]
    assert posting.skills == []
    assert posting.country_code is None
    assert posting.posted_at == datetime.fromtimestamp(1797233441, tz=UTC)
    assert "description" not in posting.raw_metadata
    assert posting.source_refs["arbeitnow_com"].attribution_url == "https://www.arbeitnow.com"


def test_parse_arbeitnow_posting_skips_malformed_and_invalid_items() -> None:
    assert parse_arbeitnow_posting({"slug": "only-slug"}, COM_DESCRIPTOR) is None
    assert (
        parse_arbeitnow_posting(
            {"slug": "x", "title": " ", "company_name": "Co", "url": "https://example.com"},
            COM_DESCRIPTOR,
        )
        is None
    )
    # Invalid country code triggers Pydantic ValidationError and skips cleanly without raising.
    assert (
        parse_arbeitnow_posting(
            {
                "slug": "valid-slug",
                "title": "Engineer",
                "company_name": "Co",
                "url": "https://example.com/job",
            },
            COM_DESCRIPTOR,
            default_country="INVALID",
        )
        is None
    )
    # Oversized slugs and multi-city locations are accepted without crashing the sync.
    long_posting = parse_arbeitnow_posting(
        {
            "slug": "a" * 300,
            "title": "Senior Engineer",
            "company_name": "Co",
            "location": ", ".join(f"City{i}" for i in range(100)),
            "url": "https://example.com/job",
        },
        COM_DESCRIPTOR,
    )
    assert long_posting is not None
    assert len(long_posting.external_id) == 300


def test_arbeitnow_adapter_paginates_and_stops_on_null_next() -> None:
    requested: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        requested.append(url)
        if url.endswith("page=2"):
            return httpx2.Response(
                200,
                json={
                    "data": [
                        {
                            "slug": "job-2",
                            "company_name": "Beta",
                            "title": "Data Engineer",
                            "description": "<p>SQL</p>",
                            "remote": False,
                            "url": "https://www.arbeitnow.com/jobs/beta/job-2",
                            "tags": ["Data"],
                            "job_types": [],
                            "location": "Munich",
                            "created_at": 1797200000,
                        }
                    ],
                    "links": {"next": None},
                    "meta": {"current_page": 2},
                },
            )
        return httpx2.Response(
            200,
            json={
                "data": [
                    {
                        "slug": "job-1",
                        "company_name": "Alpha",
                        "title": "Platform Engineer",
                        "description": "<p>K8s</p>",
                        "remote": True,
                        "url": "https://www.arbeitnow.com/jobs/alpha/job-1",
                        "tags": ["Platform"],
                        "job_types": ["Full Time"],
                        "location": "Berlin",
                        "created_at": 1797210000,
                    }
                ],
                "links": {"next": "https://www.arbeitnow.com/api/job-board-api?page=2"},
                "meta": {"current_page": 1},
            },
        )

    adapter = ArbeitnowAdapter(
        source_key="arbeitnow_com",
        base_url="https://www.arbeitnow.com/api/job-board-api",
        display_name="Arbeitnow (.com)",
        attribution_url="https://www.arbeitnow.com",
        http_client=_http_client(handler),
    )

    async def collect():
        batches = []
        async for batch in adapter.iter_batches(FetchOptions(max_pages=5, page_delay_seconds=0)):
            batches.append(batch)
        return batches

    batches = asyncio.run(collect())
    assert len(requested) == 2
    assert len(batches) == 2
    assert [p.external_id for batch in batches for p in batch] == ["job-1", "job-2"]


def test_arbeitnow_adapter_respects_incremental_since_cutoff() -> None:
    requested: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requested.append(str(request.url))
        return httpx2.Response(
            200,
            json={
                "data": [
                    {
                        "slug": "newer-job",
                        "company_name": "Alpha",
                        "title": "Backend Engineer",
                        "description": "<p>Fresh</p>",
                        "remote": True,
                        "url": "https://www.arbeitnow.com/jobs/alpha/newer-job",
                        "tags": [],
                        "job_types": [],
                        "location": "Berlin",
                        "created_at": 1797220000,
                    },
                    {
                        "slug": "older-job",
                        "company_name": "Alpha",
                        "title": "Old Role",
                        "description": "<p>Stale</p>",
                        "remote": False,
                        "url": "https://www.arbeitnow.com/jobs/alpha/older-job",
                        "tags": [],
                        "job_types": [],
                        "location": "Berlin",
                        "created_at": 1797200000,
                    },
                ],
                "links": {"next": "https://www.arbeitnow.com/api/job-board-api?page=2"},
            },
        )

    adapter = ArbeitnowAdapter(
        source_key="arbeitnow_com",
        base_url="https://www.arbeitnow.com/api/job-board-api",
        display_name="Arbeitnow (.com)",
        attribution_url="https://www.arbeitnow.com",
        http_client=_http_client(handler),
    )
    since = datetime.fromtimestamp(1797210000, tz=UTC)

    async def collect():
        return [
            p
            async for batch in adapter.iter_batches(
                FetchOptions(max_pages=5, since=since, page_delay_seconds=0)
            )
            for p in batch
        ]

    postings = asyncio.run(collect())
    assert len(requested) == 1
    assert [p.external_id for p in postings] == ["newer-job"]


def test_http_client_retries_transient_503_and_respects_429() -> None:
    calls = 0

    def flaky_handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx2.Response(503, text="busy")
        return httpx2.Response(200, json={"ok": True})

    result = asyncio.run(_http_client(flaky_handler).get_json("https://example.test/api"))
    assert result == {"ok": True}
    assert calls == 2

    def long_retry_after(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(429, headers={"Retry-After": "120"})

    with pytest.raises(JobBoardHttpError, match="Rate limited"):
        asyncio.run(_http_client(long_retry_after).get_json("https://example.test/api"))


def test_fetch_options_normalizes_naive_since_to_utc() -> None:
    naive = datetime(2026, 12, 14, 8, 0)
    options = FetchOptions(since=naive)
    assert options.since == datetime(2026, 12, 14, 8, 0, tzinfo=UTC)


def test_http_client_context_manager_reuses_and_closes_client() -> None:
    async def run() -> None:
        client = JobBoardHttpClient()
        assert client._owned_client is None
        async with client:
            first, owns_first = client._client()
            second, owns_second = client._client()
            assert first is second
            assert owns_first is False
            assert owns_second is False
        assert client._owned_client is None

    asyncio.run(run())


def test_arbeitnow_adapter_rejects_off_origin_next_url() -> None:
    requested: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requested.append(str(request.url))
        return httpx2.Response(
            200,
            json={
                "data": [
                    {
                        "slug": "job-1",
                        "company_name": "Alpha",
                        "title": "Platform Engineer",
                        "description": "<p>K8s</p>",
                        "remote": True,
                        "url": "https://www.arbeitnow.com/jobs/alpha/job-1",
                        "tags": [],
                        "job_types": [],
                        "location": "Berlin",
                        "created_at": 1797210000,
                    }
                ],
                "links": {"next": "http://169.254.169.254/latest/meta-data/"},
            },
        )

    adapter = ArbeitnowAdapter(
        source_key="arbeitnow_com",
        base_url="https://www.arbeitnow.com/api/job-board-api",
        display_name="Arbeitnow (.com)",
        attribution_url="https://www.arbeitnow.com",
        http_client=_http_client(handler),
    )

    async def collect() -> list[object]:
        return [
            p
            async for batch in adapter.iter_batches(FetchOptions(max_pages=5, page_delay_seconds=0))
            for p in batch
        ]

    with pytest.raises(JobBoardHttpError, match="does not match origin"):
        asyncio.run(collect())
    assert requested == ["https://www.arbeitnow.com/api/job-board-api"]


def test_registry_registers_arbeitnow_uk() -> None:
    client = _http_client(lambda _req: httpx2.Response(200, json={}))
    adapters = build_default_adapters(client)
    keys = [adapter.descriptor.source_key for adapter in adapters]
    assert keys == ["arbeitnow_uk"]
    assert adapters[0].descriptor.attribution_url == "https://www.arbeitnow.co.uk"

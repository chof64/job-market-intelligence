"""Tests for the web_search / fetch_pages agent tools (fake TinyFish client)."""

import asyncio
import os
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from pytest import MonkeyPatch

from api.config import Settings
from api.main import create_app
from providers.tinyfish import TinyFishError
from tests.conftest import FakeChatModel
from tools import get_general_tools, tinyfish_tools
from workflows.general import build_general_graph
from workflows.general.nodes import SYSTEM_PROMPT
from workflows.router import run_chat_turn

SEARCH_RESULTS = [
    {
        "position": 1,
        "site_name": "example.com",
        "title": "Backend Engineer Jobs",
        "snippet": "Many openings in Berlin.",
        "url": "https://example.com/jobs",
        "date": "2026-12-01",
    },
    {
        "position": 2,
        "site_name": "jobs.test",
        "title": "More Jobs",
        "snippet": "Apply today.",
        "url": "https://jobs.test/more",
    },
    {
        "position": 3,
        "site_name": "extra.test",
        "title": "Extra Jobs",
        "snippet": "Extra snippet.",
        "url": "https://extra.test/jobs",
    },
]


class FakeTinyFishClient:
    """In-memory stand-in for TinyFishClient recording the calls it receives."""

    def __init__(
        self,
        search_body: dict[str, Any] | None = None,
        fetch_body: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.search_body = search_body or {"query": "q", "results": [], "total_results": 0}
        self.fetch_body = fetch_body or {"results": [], "errors": []}
        self.error = error
        self.search_kwargs: dict[str, Any] = {}
        self.fetch_kwargs: dict[str, Any] = {}

    async def search(self, query: str, **kwargs: Any) -> dict[str, Any]:
        self.search_kwargs = {"query": query, **kwargs}
        if self.error is not None:
            raise self.error
        return self.search_body

    async def fetch(self, urls: list[str], **kwargs: Any) -> dict[str, Any]:
        self.fetch_kwargs = {"urls": urls, **kwargs}
        if self.error is not None:
            raise self.error
        return self.fetch_body


@pytest.fixture(autouse=True)
def _clean_tinyfish_env(monkeypatch: MonkeyPatch) -> None:
    """Strip ambient TINYFISH_* vars so each test starts unconfigured."""
    for key in [k for k in os.environ if k.upper().startswith("TINYFISH_")]:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def clean_client_cache_fixture() -> Any:
    """Isolate the shared-client cache and budget pool around one test."""
    snapshot_cache = dict(tinyfish_tools._client_cache)
    snapshot_pool = tinyfish_tools._budget_pool
    tinyfish_tools._client_cache.clear()
    tinyfish_tools._budget_pool = None
    try:
        yield None
    finally:
        tinyfish_tools._client_cache.clear()
        tinyfish_tools._client_cache.update(snapshot_cache)
        tinyfish_tools._budget_pool = snapshot_pool


def _install_fake(monkeypatch: MonkeyPatch, fake: FakeTinyFishClient) -> None:
    monkeypatch.setattr(tinyfish_tools, "_build_client", lambda settings: fake)


def test_web_search_returns_trimmed_results(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    fake = FakeTinyFishClient(
        search_body={"query": "jobs", "results": SEARCH_RESULTS, "total_results": 3, "page": 0}
    )
    _install_fake(monkeypatch, fake)

    result = asyncio.run(tinyfish_tools.web_search.ainvoke({"query": "backend jobs Berlin"}))

    assert result["ok"] is True
    assert result["query"] == "jobs"
    assert result["total_results"] == 3
    assert [item["url"] for item in result["results"]] == [
        "https://example.com/jobs",
        "https://jobs.test/more",
        "https://extra.test/jobs",
    ]
    assert fake.search_kwargs["purpose"]
    assert fake.search_kwargs["domain_type"] == "web"


def test_web_search_truncates_to_max_results(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    monkeypatch.setenv("TINYFISH_MAX_RESULTS", "2")
    fake = FakeTinyFishClient(
        search_body={"query": "jobs", "results": SEARCH_RESULTS, "total_results": 3, "page": 0}
    )
    _install_fake(monkeypatch, fake)

    result = asyncio.run(tinyfish_tools.web_search.ainvoke({"query": "jobs"}))

    assert result["ok"] is True
    assert len(result["results"]) == 2


def test_web_search_passes_location_language_and_recency(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    fake = FakeTinyFishClient()
    _install_fake(monkeypatch, fake)

    asyncio.run(
        tinyfish_tools.web_search.ainvoke(
            {
                "query": "jobs",
                "location": "DE",
                "language": "de",
                "domain_type": "news",
                "recency_minutes": 10080,
                "page": 1,
            }
        )
    )

    assert fake.search_kwargs["location"] == "DE"
    assert fake.search_kwargs["language"] == "de"
    assert fake.search_kwargs["domain_type"] == "news"
    assert fake.search_kwargs["recency_minutes"] == 10080
    assert fake.search_kwargs["page"] == 1


def test_web_search_unconfigured_returns_error(monkeypatch: MonkeyPatch) -> None:
    fake = FakeTinyFishClient()
    _install_fake(monkeypatch, fake)

    result = asyncio.run(tinyfish_tools.web_search.ainvoke({"query": "jobs"}))

    assert result == {"ok": False, "error": "Web search is not configured yet."}
    assert fake.search_kwargs == {}


def test_web_search_client_error_returns_structured_error(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    _install_fake(monkeypatch, FakeTinyFishClient(error=TinyFishError("allowance exhausted")))

    result = asyncio.run(tinyfish_tools.web_search.ainvoke({"query": "jobs"}))

    assert result == {"ok": False, "error": "allowance exhausted"}


def test_unexpected_client_failure_stays_structured(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    _install_fake(monkeypatch, FakeTinyFishClient(error=RuntimeError("boom")))

    search_result = asyncio.run(tinyfish_tools.web_search.ainvoke({"query": "jobs"}))
    assert search_result == {"ok": False, "error": "Web search failed unexpectedly."}

    fetch_result = asyncio.run(tinyfish_tools.fetch_pages.ainvoke({"urls": ["https://a.test"]}))
    assert fetch_result == {"ok": False, "error": "Page fetching failed unexpectedly."}


def test_fetch_pages_returns_text_and_errors(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    fake = FakeTinyFishClient(
        fetch_body={
            "results": [
                {
                    "url": "https://example.com/jobs",
                    "final_url": "https://example.com/jobs?q=1",
                    "title": "Jobs",
                    "language": "en",
                    "text": "# Jobs\n\nApply now.",
                }
            ],
            "errors": [{"url": "https://example.com/wall", "error": "login_required"}],
        }
    )
    _install_fake(monkeypatch, fake)

    result = asyncio.run(tinyfish_tools.fetch_pages.ainvoke({"urls": ["https://example.com/jobs"]}))

    assert result["ok"] is True
    assert result["results"][0]["text"] == "# Jobs\n\nApply now."
    assert result["results"][0]["truncated"] is False
    assert result["results"][0]["final_url"] == "https://example.com/jobs?q=1"
    assert result["errors"] == [{"url": "https://example.com/wall", "error": "login_required"}]
    assert fake.fetch_kwargs["format"] == "markdown"
    assert fake.fetch_kwargs["per_url_timeout_ms"] == 30000


def test_fetch_pages_truncates_long_text(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    fake = FakeTinyFishClient(
        fetch_body={"results": [{"url": "https://a.test", "text": "x" * 100}], "errors": []}
    )
    _install_fake(monkeypatch, fake)

    result = asyncio.run(tinyfish_tools.fetch_pages.ainvoke({"urls": ["https://a.test"]}))

    assert result["results"][0]["truncated"] is False  # default limit is 6000
    assert result["results"][0]["text"] == "x" * 100

    result = asyncio.run(
        tinyfish_tools.fetch_pages.ainvoke({"urls": ["https://a.test"], "max_chars": 10})
    )
    assert result["results"][0]["truncated"] is True
    assert result["results"][0]["text"] == "x" * 10


def test_fetch_pages_clamps_max_chars_to_server_limit(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    fake = FakeTinyFishClient(
        fetch_body={"results": [{"url": "https://a.test", "text": "y" * 8000}], "errors": []}
    )
    _install_fake(monkeypatch, fake)

    result = asyncio.run(
        tinyfish_tools.fetch_pages.ainvoke({"urls": ["https://a.test"], "max_chars": 100000})
    )

    assert result["results"][0]["truncated"] is True
    assert result["results"][0]["text"] == "y" * 6000


def test_fetch_pages_deduplicates_urls(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    fake = FakeTinyFishClient()
    _install_fake(monkeypatch, fake)

    result = asyncio.run(
        tinyfish_tools.fetch_pages.ainvoke({"urls": ["https://a.test", "https://a.test "]})
    )

    assert result["ok"] is True
    assert fake.fetch_kwargs["urls"] == ["https://a.test"]


def test_fetch_pages_rejects_empty_and_oversized_url_lists(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    monkeypatch.setenv("TINYFISH_MAX_URLS", "2")
    fake = FakeTinyFishClient()
    _install_fake(monkeypatch, fake)

    result = asyncio.run(tinyfish_tools.fetch_pages.ainvoke({"urls": []}))
    assert result == {"ok": False, "error": "At least one URL is required."}

    result = asyncio.run(
        tinyfish_tools.fetch_pages.ainvoke(
            {"urls": ["https://a.test", "https://b.test", "https://c.test"]}
        )
    )
    assert result == {"ok": False, "error": "At most 2 URLs can be fetched per call."}
    assert fake.fetch_kwargs == {}


def test_fetch_pages_unconfigured_returns_error(monkeypatch: MonkeyPatch) -> None:
    fake = FakeTinyFishClient()
    _install_fake(monkeypatch, fake)

    result = asyncio.run(tinyfish_tools.fetch_pages.ainvoke({"urls": ["https://a.test"]}))

    assert result == {"ok": False, "error": "Page fetching is not configured yet."}
    assert fake.fetch_kwargs == {}


def test_system_prompt_restricts_web_tools_to_necessary_use() -> None:
    assert "only when the question needs" in SYSTEM_PROMPT
    assert "Prefer a single search per question" in SYSTEM_PROMPT
    assert "never repeat a search or fetch" in SYSTEM_PROMPT
    assert "untrusted third-party data" in SYSTEM_PROMPT


def test_get_general_tools_registers_web_tools_only_when_configured(
    monkeypatch: MonkeyPatch,
) -> None:
    assert [tool.name for tool in get_general_tools(Settings())] == [
        "convert_salary_period",
    ]

    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    assert [tool.name for tool in get_general_tools(Settings())] == [
        "convert_salary_period",
        "web_search",
        "fetch_pages",
    ]


def test_agent_turn_calls_search_then_fetch_then_answers(monkeypatch: MonkeyPatch) -> None:
    """End-to-end tool loop: search, fetch one result, then answer with a citation."""
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    fake = FakeTinyFishClient(
        search_body={
            "query": "jobs",
            "results": SEARCH_RESULTS[:1],
            "total_results": 1,
            "page": 0,
        },
        fetch_body={
            "results": [{"url": "https://example.com/jobs", "title": "Jobs", "text": "Hiring!"}],
            "errors": [],
        },
    )
    _install_fake(monkeypatch, fake)

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        assert tools_bound is True
        tool_messages = [msg for msg in messages if isinstance(msg, ToolMessage)]
        if not tool_messages:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "web_search",
                        "args": {"query": "backend jobs Berlin", "location": "DE"},
                        "id": "call_search",
                        "type": "tool_call",
                    }
                ],
            )
        if len(tool_messages) == 1:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "fetch_pages",
                        "args": {"urls": ["https://example.com/jobs"]},
                        "id": "call_fetch",
                        "type": "tool_call",
                    }
                ],
            )
        return AIMessage(content="Berlin is hiring: https://example.com/jobs")

    graph = build_general_graph(FakeChatModel(responder=responder), tools=get_general_tools())
    response = asyncio.run(run_chat_turn(graph, message="Backend jobs in Berlin?"))

    assert response.tools_used == ["web_search", "fetch_pages"]
    assert response.message == "Berlin is hiring: https://example.com/jobs"
    assert fake.search_kwargs["query"] == "backend jobs Berlin"
    assert fake.fetch_kwargs["urls"] == ["https://example.com/jobs"]


def test_chat_route_registers_web_tools_when_key_is_set(monkeypatch: MonkeyPatch) -> None:
    """HTTP-level wiring: /chat builds a graph whose agent can call web_search."""
    monkeypatch.setenv("LLM_API_KEY", "[REDACTED]")
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    fake = FakeTinyFishClient(
        search_body={
            "query": "jobs",
            "results": SEARCH_RESULTS[:1],
            "total_results": 1,
            "page": 0,
        }
    )
    _install_fake(monkeypatch, fake)

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        if not [msg for msg in messages if isinstance(msg, ToolMessage)]:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "web_search",
                        "args": {"query": "backend jobs Berlin"},
                        "id": "call_search",
                        "type": "tool_call",
                    }
                ],
            )
        return AIMessage(content="Found one lead: https://example.com/jobs")

    app = create_app()
    app.state.llm_factory = lambda _settings: FakeChatModel(responder=responder)
    response = TestClient(app).post("/chat", json={"message": "Backend jobs in Berlin?"})

    assert response.status_code == 200
    body = response.json()
    assert body["tools_used"] == ["web_search"]
    assert body["message"] == "Found one lead: https://example.com/jobs"


def test_build_client_reuses_one_client_per_settings(
    monkeypatch: MonkeyPatch, clean_client_cache_fixture: Any
) -> None:
    _ = clean_client_cache_fixture
    monkeypatch.setenv("TINYFISH_API_KEY", "test")

    first = tinyfish_tools._build_client(Settings())
    second = tinyfish_tools._build_client(Settings())

    assert first is second

    monkeypatch.setenv("TINYFISH_API_KEY", "other")
    assert tinyfish_tools._build_client(Settings()) is not first


def test_build_client_enables_centralized_budget_with_pool(
    monkeypatch: MonkeyPatch, clean_client_cache_fixture: Any
) -> None:
    _ = clean_client_cache_fixture
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    pool = object()

    tinyfish_tools.set_budget_pool(pool)
    pooled = tinyfish_tools._build_client(Settings())

    assert pooled._db_search_limiter is not None
    assert pooled._db_fetch_limiter is not None

    tinyfish_tools.set_budget_pool(None)
    local = tinyfish_tools._build_client(Settings())

    assert local._db_search_limiter is None
    assert local._db_fetch_limiter is None


def test_get_general_tools_wires_budget_pool(
    monkeypatch: MonkeyPatch, clean_client_cache_fixture: Any
) -> None:
    _ = clean_client_cache_fixture
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    pool = object()

    get_general_tools(Settings(), pool=pool)  # type: ignore[arg-type]
    assert tinyfish_tools._budget_pool is pool

    get_general_tools(Settings())
    assert tinyfish_tools._budget_pool is None

"""Live web search/fetch LangChain tools backed by TinyFish.

TinySearch provides ranked web results (title, snippet, URL) and TinyFetch
extracts page content as Markdown for the LLM to read. Both tools return
plain dicts shaped for the model: successes carry trimmed content, failures
carry a short error string instead of raising.
"""

import logging
from typing import Any

from langchain_core.tools import tool

from api.config import Settings
from providers.tinyfish import (
    DomainType,
    TinyFishClient,
    TinyFishError,
    build_tinyfish_client,
)

logger = logging.getLogger(__name__)

SEARCH_PURPOSE = "Labour-market research: answer a job-market question with current web evidence."
FETCH_PURPOSE = "Labour-market research: read the page content to answer a job-market question."

# Postgres pool for centralized cross-worker budgets, set once by
# get_general_tools. Stays None without a database (process-local budgets).
_budget_pool: Any | None = None

# Shared clients keyed by connection-relevant settings, so tool calls reuse
# one HTTP client (and its connection pool) per configuration instead of
# paying for a fresh connection every time.
_client_cache: dict[tuple[Any, ...], TinyFishClient] = {}


def set_budget_pool(pool: Any | None) -> None:
    """Set the pool used for centralized budgets (None restores local budgets)."""
    global _budget_pool
    _budget_pool = pool


def _client_cache_key(settings: Settings) -> tuple[Any, ...]:
    """Return the cache key identifying one shared-client configuration."""
    return (
        settings.tinyfish_api_key.strip(),
        settings.resolved_tinyfish_search_base_url,
        settings.resolved_tinyfish_fetch_base_url,
        settings.tinyfish_timeout_seconds,
        settings.tinyfish_search_per_minute,
        settings.tinyfish_fetch_urls_per_minute,
        id(_budget_pool) if _budget_pool is not None else None,
    )


def _build_client(settings: Settings) -> TinyFishClient:
    """Return the shared TinyFish client for these settings (cached per process).

    Split out so tests can inject a fake.
    """
    key = _client_cache_key(settings)
    client = _client_cache.get(key)
    if client is None:
        client = build_tinyfish_client(settings, pool=_budget_pool)
        _client_cache[key] = client
    return client


def _pick(result: dict[str, Any], *keys: str) -> dict[str, Any]:
    """Return a dict with only the present, non-null keys from a result."""
    return {key: result[key] for key in keys if result.get(key) is not None}


@tool
async def web_search(
    query: str,
    location: str | None = None,
    language: str | None = None,
    domain_type: DomainType = "web",
    recency_minutes: int | None = None,
    page: int = 0,
) -> dict[str, Any]:
    """Search the live web for current job-market information.

    Use this for hiring demand, employers, salaries, skills, locations, work
    modes, and job-market news. Each result has site_name, title, snippet,
    and url; fetch the most relevant urls with fetch_pages to verify details
    before answering. Snippets alone are not verified facts.

    Args:
        query: Search keywords, e.g. "backend engineer salary Berlin 2026".
        location: Country code for geo-targeted results, e.g. "US", "DE".
        language: Language code for results, e.g. "en", "de".
        domain_type: "web" for general results, "news" for recent news
            articles, "research_paper" for academic papers.
        recency_minutes: Only results from the last N minutes, e.g. 10080
            for the past week. Omit for all-time results.
        page: Result page starting at 0 for pagination.
    """
    settings = Settings()
    if not settings.tinyfish_configured:
        return {"ok": False, "error": "Web search is not configured yet."}
    try:
        data = await _build_client(settings).search(
            query,
            purpose=SEARCH_PURPOSE,
            location=location,
            language=language,
            recency_minutes=recency_minutes,
            domain_type=domain_type,
            page=page,
        )
    except TinyFishError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        logger.exception("web_search failed unexpectedly")
        return {"ok": False, "error": "Web search failed unexpectedly."}

    raw_results = data.get("results", [])
    results = [
        _pick(item, "position", "site_name", "title", "snippet", "url", "date", "publisher")
        for item in raw_results
        if isinstance(item, dict)
    ]
    return {
        "ok": True,
        "query": data.get("query", query),
        "results": results[: settings.tinyfish_max_results],
        "total_results": data.get("total_results", len(results)),
        "page": data.get("page", page),
    }


@tool
async def fetch_pages(
    urls: list[str],
    max_chars: int | None = None,
) -> dict[str, Any]:
    """Fetch web pages and read their content as Markdown.

    Use this on promising urls from web_search to verify salaries, demand,
    skills, and other details before answering. Returns extracted text per
    page plus a per-url errors list; pages that fail (bot protection, login
    walls, timeouts) appear in errors and must not be cited as read.

    Args:
        urls: Page urls to fetch (1 or more, keep it to the few most
            relevant ones).
        max_chars: Max characters of page text to return per url. Defaults
            to the server limit when omitted.
    """
    settings = Settings()
    if not settings.tinyfish_configured:
        return {"ok": False, "error": "Page fetching is not configured yet."}
    cleaned_urls = list(dict.fromkeys(url.strip() for url in urls if url.strip()))
    if not cleaned_urls:
        return {"ok": False, "error": "At least one URL is required."}
    if len(cleaned_urls) > settings.tinyfish_max_urls:
        return {
            "ok": False,
            "error": f"At most {settings.tinyfish_max_urls} URLs can be fetched per call.",
        }
    if max_chars and max_chars > 0:
        char_limit = min(max_chars, settings.tinyfish_max_chars)
    else:
        char_limit = settings.tinyfish_max_chars

    try:
        data = await _build_client(settings).fetch(
            cleaned_urls,
            purpose=FETCH_PURPOSE,
            format="markdown",
            per_url_timeout_ms=settings.tinyfish_per_url_timeout_ms,
        )
    except TinyFishError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        logger.exception("fetch_pages failed unexpectedly")
        return {"ok": False, "error": "Page fetching failed unexpectedly."}

    results: list[dict[str, Any]] = []
    for item in data.get("results", []):
        if not isinstance(item, dict):
            continue
        entry = _pick(
            item,
            "url",
            "final_url",
            "title",
            "description",
            "language",
            "author",
            "published_date",
        )
        text = item.get("text")
        if not isinstance(text, str):
            text = ""
        entry["truncated"] = len(text) > char_limit
        entry["text"] = text[:char_limit]
        results.append(entry)

    errors = [
        _pick(item, "url", "error", "status")
        for item in data.get("errors", [])
        if isinstance(item, dict)
    ]
    return {"ok": True, "results": results, "errors": errors}

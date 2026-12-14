"""TinyFish web search/fetch HTTP client (TinySearch + TinyFetch REST APIs)."""

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Literal

import httpx2

from api.config import (
    DEFAULT_TINYFISH_FETCH_BASE_URL,
    DEFAULT_TINYFISH_SEARCH_BASE_URL,
    Settings,
)

logger = logging.getLogger(__name__)

MAX_RETRIES = 2
RETRY_BACKOFF_SECONDS = (0.5, 1.0)

DomainType = Literal["web", "news", "research_paper"]
FetchFormat = Literal["markdown", "html", "json"]


class TinyFishError(RuntimeError):
    """Raised when a TinySearch/TinyFetch request fails without a usable result."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class _RetryableError(TinyFishError):
    """Internal marker for failures worth retrying with backoff."""


class RateLimiter:
    """Sliding-window limiter: at most `limit` hits per `window_seconds`."""

    def __init__(self, limit: int, window_seconds: float = 60.0) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._hits: deque[float] = deque()

    def _prune(self, now: float) -> None:
        """Drop hits that fell out of the window."""
        cutoff = now - self.window_seconds
        while self._hits and self._hits[0] <= cutoff:
            self._hits.popleft()

    def acquire(self, n: int = 1) -> float | None:
        """Take n budget units; return None, else seconds until budget frees up."""
        now = time.monotonic()
        self._prune(now)
        if len(self._hits) + n <= self.limit:
            for _ in range(n):
                self._hits.append(now)
            return None
        return max(0.0, self._hits[0] + self.window_seconds - now)

    @property
    def remaining(self) -> int:
        """Return unused budget units in the current window."""
        self._prune(time.monotonic())
        return max(0, self.limit - len(self._hits))

    def reset(self) -> None:
        """Clear recorded hits (tests)."""
        self._hits.clear()


# Process-wide budgets shared by all turns so concurrent chats stay under the
# TinyFish per-minute limits together. Limits refresh from settings whenever a
# client is built; tests can pass dedicated limiters per client instead.
search_rate_limiter = RateLimiter(limit=30)
fetch_rate_limiter = RateLimiter(limit=150)


def _parse_error_body(response: httpx2.Response) -> tuple[str | None, str, str | None]:
    """Return (code, message, reason) from a TinyFish error body, defensively."""
    try:
        body = response.json()
    except ValueError:
        return None, f"HTTP {response.status_code}", None
    if not isinstance(body, dict):
        return None, f"HTTP {response.status_code}", None
    error = body.get("error")
    if not isinstance(error, dict):
        return None, f"HTTP {response.status_code}", None
    code = error.get("code")
    message = error.get("message") or f"HTTP {response.status_code}"
    details = error.get("details")
    reason = details.get("reason") if isinstance(details, dict) else None
    return (
        code if isinstance(code, str) else None,
        message if isinstance(message, str) else f"HTTP {response.status_code}",
        reason if isinstance(reason, str) else None,
    )


@dataclass
class TinyFishClient:
    """Async client for the TinySearch GET and TinyFetch POST endpoints."""

    api_key: str
    search_base_url: str = DEFAULT_TINYFISH_SEARCH_BASE_URL
    fetch_base_url: str = DEFAULT_TINYFISH_FETCH_BASE_URL
    timeout_seconds: float = 150.0
    max_retries: int = MAX_RETRIES
    # Optional injected client for tests (uses MockTransport). When None, a
    # short-lived client is created per request.
    http_client: httpx2.AsyncClient | None = None
    # Budget guards; default to the process-wide shared limiters.
    search_limiter: RateLimiter | None = None
    fetch_limiter: RateLimiter | None = None

    def __post_init__(self) -> None:
        if self.search_limiter is None:
            self.search_limiter = search_rate_limiter
        if self.fetch_limiter is None:
            self.fetch_limiter = fetch_rate_limiter

    def _client(self) -> tuple[httpx2.AsyncClient, bool]:
        """Return the HTTP client to use plus whether the caller owns it."""
        if self.http_client is not None:
            return self.http_client, False
        return httpx2.AsyncClient(timeout=self.timeout_seconds), True

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send one request with bounded retries, returning the decoded JSON body."""
        attempt = 0
        while True:
            try:
                return await self._send_once(method, url, params=params, payload=payload)
            except _RetryableError as exc:
                if attempt >= self.max_retries:
                    raise
                delay = RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)]
                logger.warning(
                    "TinyFish %s %s failed (%s); retrying in %.1fs",
                    method,
                    url,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
                attempt += 1

    async def _send_once(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None,
        payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Send one HTTP request, translating transport/HTTP failures to errors."""
        client, owns_client = self._client()
        try:
            response = await client.request(
                method,
                url,
                headers={"X-API-Key": self.api_key},
                params=params,
                json=payload,
            )
        except httpx2.TimeoutException as exc:
            # Already waited the full per-request budget; retrying would just
            # stall the turn again instead of failing fast.
            raise TinyFishError(
                f"TinyFish request timed out after {self.timeout_seconds:g}s."
            ) from exc
        except httpx2.InvalidURL as exc:
            raise TinyFishError(f"Invalid TinyFish URL or base URL: {exc}") from exc
        except (httpx2.TooManyRedirects, httpx2.UnsupportedProtocol) as exc:
            raise TinyFishError(f"TinyFish request failed: {exc}") from exc
        except httpx2.RequestError as exc:
            raise _RetryableError(f"TinyFish request failed: {exc}") from exc
        finally:
            if owns_client:
                await client.aclose()

        if response.status_code == 200:
            try:
                data = response.json()
            except ValueError as exc:
                raise TinyFishError("TinyFish returned an invalid JSON response.") from exc
            if not isinstance(data, dict):
                raise TinyFishError("TinyFish returned an unexpected response shape.")
            return data

        code, message, reason = _parse_error_body(response)
        status = response.status_code
        if status == 401:
            raise TinyFishError(
                "TinyFish API key was rejected (401). Check TINYFISH_API_KEY.",
                status=status,
                code=code,
            )
        if status == 402:
            raise TinyFishError(
                "TinyFish free allowance is used up and the wallet balance is empty "
                "(402). Top up the wallet or wait for the daily reset.",
                status=status,
                code=code,
            )
        if status == 429:
            if reason == "free_allowance_exhausted":
                raise TinyFishError(
                    "TinyFish daily free allowance is exhausted (429). Wait until "
                    "00:00 UTC or enable wallet spending.",
                    status=status,
                    code=code,
                )
            raise TinyFishError(
                "TinyFish per-minute rate limit exceeded (429). Answer with "
                "information gathered so far instead of retrying.",
                status=status,
                code=code,
            )
        if status == 503:
            raise _RetryableError(
                f"TinyFish service is temporarily unavailable (503): {message}",
                status=status,
                code=code,
            )
        raise TinyFishError(
            f"TinyFish request failed ({status} {code or message}).",
            status=status,
            code=code,
        )

    async def search(
        self,
        query: str,
        *,
        purpose: str | None = None,
        location: str | None = None,
        language: str | None = None,
        include_domains: str | None = None,
        exclude_domains: str | None = None,
        recency_minutes: int | None = None,
        after_date: str | None = None,
        before_date: str | None = None,
        domain_type: DomainType = "web",
        page: int = 0,
    ) -> dict[str, Any]:
        """Run one TinySearch query and return the decoded response body."""
        cleaned = query.strip()
        if not cleaned:
            raise TinyFishError("Search query must not be empty.")
        if len(cleaned) > 2000:
            raise TinyFishError("Search query must be at most 2000 characters.")
        if recency_minutes is not None and (after_date or before_date):
            raise TinyFishError("recency_minutes cannot be combined with after_date/before_date.")
        if page < 0 or page > 10:
            raise TinyFishError("Search page must be between 0 and 10.")
        limiter = self.search_limiter or search_rate_limiter
        if limiter.acquire() is not None:
            raise TinyFishError(
                f"Web search budget exhausted ({limiter.limit} searches/min). "
                "Answer with information gathered so far instead of searching again."
            )

        params: dict[str, Any] = {"query": cleaned, "domain_type": domain_type, "page": page}
        optional = {
            "purpose": purpose,
            "location": location,
            "language": language,
            "include_domains": include_domains,
            "exclude_domains": exclude_domains,
            "recency_minutes": recency_minutes,
            "after_date": after_date,
            "before_date": before_date,
        }
        for key, value in optional.items():
            if value is not None and value != "":
                params[key] = value

        data = await self._request("GET", self.search_base_url, params=params)
        if not isinstance(data.get("results"), list):
            raise TinyFishError("TinySearch returned an unexpected response shape.")
        return data

    async def fetch(
        self,
        urls: list[str],
        *,
        purpose: str | None = None,
        format: FetchFormat = "markdown",
        links: bool = False,
        per_url_timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """Fetch up to 10 URLs with TinyFetch and return the decoded response body."""
        cleaned_urls = [url.strip() for url in urls if url.strip()]
        if not cleaned_urls:
            raise TinyFishError("At least one URL is required.")
        if len(cleaned_urls) > 10:
            raise TinyFishError("At most 10 URLs can be fetched per request.")
        limiter = self.fetch_limiter or fetch_rate_limiter
        if limiter.acquire(len(cleaned_urls)) is not None:
            raise TinyFishError(
                f"Page-fetch budget exhausted ({limiter.limit} URLs/min, "
                f"{limiter.remaining} left). Fetch fewer URLs or answer with "
                "information gathered so far."
            )

        payload: dict[str, Any] = {"urls": cleaned_urls, "format": format, "links": links}
        if purpose:
            payload["purpose"] = purpose
        if per_url_timeout_ms is not None:
            payload["per_url_timeout_ms"] = per_url_timeout_ms

        data = await self._request("POST", self.fetch_base_url, payload=payload)
        if not isinstance(data.get("results"), list) or not isinstance(data.get("errors"), list):
            raise TinyFishError("TinyFetch returned an unexpected response shape.")
        return data


def build_tinyfish_client(settings: Settings) -> TinyFishClient:
    """Create a TinyFishClient from application settings."""
    search_rate_limiter.limit = settings.tinyfish_search_per_minute
    fetch_rate_limiter.limit = settings.tinyfish_fetch_urls_per_minute
    return TinyFishClient(
        api_key=settings.tinyfish_api_key.strip(),
        search_base_url=settings.resolved_tinyfish_search_base_url,
        fetch_base_url=settings.resolved_tinyfish_fetch_base_url,
        timeout_seconds=settings.tinyfish_timeout_seconds,
    )

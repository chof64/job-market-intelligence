"""Shared async HTTP client for job-board API adapters."""

import asyncio
import logging
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Self

import httpx2

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "JobMarketIntelligence/0.1 (+https://github.com/chof64/job-market-intelligence)"
)
DEFAULT_RETRY_BACKOFF_SECONDS = (1.0, 2.5)
MAX_RETRY_AFTER_SECONDS = 10.0
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class JobBoardHttpError(RuntimeError):
    """Raised when a job-board API request fails without a usable response."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.url = url


class _RetryableHttpError(JobBoardHttpError):
    """Internal marker for transient HTTP/network failures worth retrying."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        url: str | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message, status=status, url=url)
        self.retry_after_seconds = retry_after_seconds


def _parse_retry_after(header_value: str | None) -> float | None:
    """Parse a numeric Retry-After header in seconds, or return None."""
    if not header_value:
        return None
    try:
        seconds = float(header_value.strip())
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


@dataclass
class JobBoardHttpClient:
    """Resilient async JSON GET client shared across all board adapters."""

    timeout_seconds: float = 30.0
    max_retries: int = 2
    user_agent: str = DEFAULT_USER_AGENT
    retry_backoff_seconds: tuple[float, ...] = DEFAULT_RETRY_BACKOFF_SECONDS
    # Optional injected client for tests (uses httpx2.MockTransport).
    http_client: httpx2.AsyncClient | None = None
    _owned_client: httpx2.AsyncClient | None = field(default=None, init=False, repr=False)

    async def __aenter__(self) -> Self:
        """Open a reusable HTTP client for the lifetime of one sync cycle."""
        if self.http_client is None and self._owned_client is None:
            self._owned_client = httpx2.AsyncClient(
                timeout=self.timeout_seconds,
                follow_redirects=True,
            )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        _ = (exc_type, exc, tb)
        await self.aclose()

    async def aclose(self) -> None:
        """Close the internally managed AsyncClient, if open."""
        if self._owned_client is not None:
            client = self._owned_client
            self._owned_client = None
            await client.aclose()

    def _client(self) -> tuple[httpx2.AsyncClient, bool]:
        if self.http_client is not None:
            return self.http_client, False
        if self._owned_client is not None:
            return self._owned_client, False
        return (
            httpx2.AsyncClient(
                timeout=self.timeout_seconds,
                follow_redirects=True,
            ),
            True,
        )

    async def get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Fetch JSON from url with bounded retries on transient failures."""
        attempt = 0
        while True:
            try:
                return await self._get_once(url, params=params, headers=headers)
            except _RetryableHttpError as exc:
                if attempt >= self.max_retries:
                    raise JobBoardHttpError(str(exc), status=exc.status, url=exc.url) from exc
                if exc.retry_after_seconds is not None:
                    if exc.retry_after_seconds > MAX_RETRY_AFTER_SECONDS:
                        raise JobBoardHttpError(
                            f"Rate limited by {url} (Retry-After={exc.retry_after_seconds:g}s).",
                            status=exc.status,
                            url=url,
                        ) from exc
                    delay = exc.retry_after_seconds
                else:
                    delay = self.retry_backoff_seconds[
                        min(attempt, len(self.retry_backoff_seconds) - 1)
                    ]
                logger.warning(
                    "Job board request %s failed (%s); retrying in %.1fs",
                    url,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
                attempt += 1

    async def _get_once(
        self,
        url: str,
        *,
        params: dict[str, Any] | None,
        headers: dict[str, str] | None,
    ) -> Any:
        merged_headers = {
            "Accept": "application/json",
            "User-Agent": self.user_agent,
            **(headers or {}),
        }
        client, owns_client = self._client()
        try:
            response = await client.get(url, params=params, headers=merged_headers)
        except httpx2.TimeoutException as exc:
            raise JobBoardHttpError(
                f"Job board request timed out after {self.timeout_seconds:g}s: {url}",
                url=url,
            ) from exc
        except (httpx2.InvalidURL, httpx2.TooManyRedirects, httpx2.UnsupportedProtocol) as exc:
            raise JobBoardHttpError(f"Job board request failed: {exc}", url=url) from exc
        except httpx2.RequestError as exc:
            raise _RetryableHttpError(f"Network error fetching {url}: {exc}", url=url) from exc
        finally:
            if owns_client:
                await client.aclose()

        status = response.status_code
        if status == 200:
            try:
                return response.json()
            except ValueError as exc:
                raise JobBoardHttpError(
                    f"Job board returned invalid JSON from {url}.",
                    status=status,
                    url=url,
                ) from exc

        if status in RETRYABLE_STATUS_CODES:
            retry_after = _parse_retry_after(response.headers.get("retry-after"))
            raise _RetryableHttpError(
                f"Job board returned HTTP {status} for {url}.",
                status=status,
                url=url,
                retry_after_seconds=retry_after,
            )

        raise JobBoardHttpError(
            f"Job board returned HTTP {status} for {url}.",
            status=status,
            url=url,
        )

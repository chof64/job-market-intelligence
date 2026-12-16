"""FX rate storage, Frankfurter refresh, and baseline fallback for USD normalization."""

import logging
import math
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from psycopg_pool import AsyncConnectionPool

from data.clock import ensure_utc as _ensure_utc
from data.clock import utcnow as _utcnow
from data.http import JobBoardHttpClient, JobBoardHttpError
from db.analysis import get_fx_rates, upsert_fx_rates
from schemas.analysis import FxRate

logger = logging.getLogger(__name__)

FRANKFURTER_LATEST_URL = "https://api.frankfurter.dev/v1/latest?base=USD"
DEFAULT_FX_AS_OF_DATE = date(2026, 12, 1)

# Baseline 1-unit-to-USD fallback rates so enrichment works offline or if the
# public FX endpoint is unreachable. Refreshed daily from Frankfurter when enabled.
DEFAULT_FX_RATES_TO_USD: dict[str, float] = {
    "USD": 1.0,
    "GBP": 1.27,
    "EUR": 1.08,
    "CHF": 1.13,
    "CAD": 0.72,
    "AUD": 0.65,
    "NZD": 0.59,
    "SGD": 0.75,
    "HKD": 0.1285,
    "SEK": 0.095,
    "NOK": 0.092,
    "DKK": 0.145,
    "PLN": 0.25,
    "CZK": 0.043,
    "JPY": 0.0066,
    "INR": 0.0118,
    "BRL": 0.175,
    "MXN": 0.050,
    "ZAR": 0.055,
    "ILS": 0.27,
    "AED": 0.2723,
}


def default_fx_rate_records() -> list[FxRate]:
    """Return baseline fallback FxRate records."""
    return [
        FxRate(
            currency_code=code,
            rate_to_usd=rate,
            source="default_fallback",
            as_of_date=DEFAULT_FX_AS_OF_DATE,
        )
        for code, rate in sorted(DEFAULT_FX_RATES_TO_USD.items())
    ]


def parse_frankfurter_payload(payload: Any) -> list[FxRate]:
    """Parse a Frankfurter `base=USD` JSON response into rate_to_usd FxRate records."""
    if not isinstance(payload, dict):
        raise TypeError("Frankfurter FX payload must be a JSON object.")

    base = payload.get("base")
    if not isinstance(base, str) or base.strip().upper() != "USD":
        raise ValueError(f"Expected Frankfurter base=USD, got {base!r}.")

    raw_date = payload.get("date")
    if not isinstance(raw_date, str):
        raise TypeError("Frankfurter FX payload missing string 'date'.")
    as_of = date.fromisoformat(raw_date.strip())

    raw_rates = payload.get("rates")
    if not isinstance(raw_rates, dict) or not raw_rates:
        raise ValueError("Frankfurter FX payload missing non-empty 'rates'.")

    parsed: list[FxRate] = [
        FxRate(
            currency_code="USD",
            rate_to_usd=1.0,
            source="frankfurter",
            as_of_date=as_of,
        )
    ]
    for code, per_usd in raw_rates.items():
        if not isinstance(code, str):
            continue
        clean_code = code.strip().upper()
        if len(clean_code) != 3 or not clean_code.isalpha() or clean_code == "USD":
            continue
        if isinstance(per_usd, bool):
            continue
        try:
            numeric = float(per_usd)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(numeric) or numeric <= 0:
            continue
        parsed.append(
            FxRate(
                currency_code=clean_code,
                rate_to_usd=round(1.0 / numeric, 6),
                source="frankfurter",
                as_of_date=as_of,
            )
        )
    return parsed


async def fetch_latest_fx_rates(
    http_client: JobBoardHttpClient,
    *,
    url: str = FRANKFURTER_LATEST_URL,
) -> list[FxRate]:
    """Fetch latest USD-based FX rates from Frankfurter (ECB data, no API key)."""
    payload = await http_client.get_json(url)
    return parse_frankfurter_payload(payload)


def _rates_are_fresh(
    stored: dict[str, FxRate],
    *,
    max_age_hours: float,
    now: datetime,
) -> bool:
    if not stored or "USD" not in stored:
        return False
    live_fetches = [
        _ensure_utc(rate.fetched_at)
        for rate in stored.values()
        if rate.source != "default_fallback" and rate.fetched_at is not None
    ]
    if not live_fetches:
        return False
    newest = max(live_fetches)
    return (now - newest) < timedelta(hours=max_age_hours)


async def load_or_refresh_fx_rates(
    pool: AsyncConnectionPool,
    *,
    http_client: JobBoardHttpClient | None = None,
    refresh_enabled: bool = True,
    max_age_hours: float = 24.0,
    now_fn: Callable[[], datetime] = _utcnow,
) -> dict[str, float]:
    """Return currency->USD rates, refreshing from Frankfurter when stale or empty.

    Always merges baseline fallback rates underneath live/DB rates so minor
    currencies or transient FX API outages never block posting enrichment.
    """
    stored = await get_fx_rates(pool)
    now = _ensure_utc(now_fn())

    if (
        refresh_enabled
        and http_client is not None
        and not _rates_are_fresh(stored, max_age_hours=max_age_hours, now=now)
    ):
        try:
            fetched = await fetch_latest_fx_rates(http_client)
            await upsert_fx_rates(pool, fetched)
            for rate in fetched:
                stored[rate.currency_code] = rate
            logger.info("Refreshed %d FX rates from Frankfurter", len(fetched))
        except (JobBoardHttpError, TypeError, ValueError) as exc:
            logger.warning("FX rate refresh failed; using stored/fallback rates: %s", exc)

    if not stored:
        fallback_records = default_fx_rate_records()
        await upsert_fx_rates(pool, fallback_records)
        for rate in fallback_records:
            stored[rate.currency_code] = rate

    merged = dict(DEFAULT_FX_RATES_TO_USD)
    for code, rate in stored.items():
        merged[code] = rate.rate_to_usd
    merged["USD"] = 1.0
    return merged

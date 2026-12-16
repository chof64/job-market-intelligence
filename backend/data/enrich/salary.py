"""Deterministic JD salary extraction, period annualization, and USD normalization."""

import math
import re
from collections.abc import Mapping
from functools import lru_cache

from data.enrich.fx import DEFAULT_FX_RATES_TO_USD
from schemas.analysis import ExtractedSalary
from schemas.jobs import SalaryPeriod

# Sanity bounds applied to regex-extracted salaries (annual USD equivalent)
# to reject stipends, funding rounds, revenue figures, and typos.
MIN_EXTRACTED_ANNUAL_USD = 8_000.0
MAX_EXTRACTED_ANNUAL_USD = 1_000_000.0
MIN_INFERRED_ANNUAL_USD = 15_000.0
MAX_RANGE_MULTIPLIER = 3.5

_SYMBOL_TO_CURRENCY: dict[str, str] = {
    "£": "GBP",
    "€": "EUR",
    "$": "USD",
    "us$": "USD",
    "usd$": "USD",
    "c$": "CAD",
    "ca$": "CAD",
    "cad$": "CAD",
    "a$": "AUD",
    "au$": "AUD",
    "aud$": "AUD",
    "nz$": "NZD",
    "s$": "SGD",
    "hk$": "HKD",
    "¥": "JPY",
    "₹": "INR",
    "r$": "BRL",
}

_COUNTRY_DEFAULT_CURRENCY: dict[str, str] = {
    "GB": "GBP",
    "US": "USD",
    "CA": "CAD",
    "AU": "AUD",
    "NZ": "NZD",
    "CH": "CHF",
    "SE": "SEK",
    "NO": "NOK",
    "DK": "DKK",
    "PL": "PLN",
    "CZ": "CZK",
    "SG": "SGD",
    "JP": "JPY",
    "IN": "INR",
    "BR": "BRL",
    "IL": "ILS",
    "AE": "AED",
    "DE": "EUR",
    "FR": "EUR",
    "NL": "EUR",
    "ES": "EUR",
    "IT": "EUR",
    "AT": "EUR",
    "IE": "EUR",
    "FI": "EUR",
    "PT": "EUR",
    "BE": "EUR",
}

_PREFIX_SYMBOLS = (
    r"(?:(?<![A-Za-z])(?:US\$|USD\$|CA\$|CAD\$|C\$|AU\$|AUD\$|A\$|NZ\$|S\$|HK\$|R\$)|[£€$¥₹])"
)
_SUFFIX_SYMBOLS = r"[£€$]"
_NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?"


@lru_cache(maxsize=8)
def _salary_patterns(codes: tuple[str, ...]) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """Compile prefix/suffix salary regexes for a sorted currency-code tuple.

    Built from the active FX table (live + fallback) so newly covered money
    types match; cached because the code set only changes on FX refresh.
    """
    code_alt = "|".join(re.escape(code) for code in codes)
    prefix_cur = rf"(?:{_PREFIX_SYMBOLS}|\b(?:{code_alt})\b)"
    suffix_cur = rf"(?:{_SUFFIX_SYMBOLS}|\b(?:{code_alt})\b)"
    # Prefix: "£65,000 - £80,000", "$140k–$165k", "EUR 70.000 to 85.000", "£550/day".
    # Use horizontal whitespace ([ \t]) so matches never consume trailing newlines
    # into the next bullet/line.
    prefix_re = re.compile(
        rf"(?P<cur>{prefix_cur})[ \t]*"
        rf"(?P<min>{_NUM})(?:[ \t]*(?P<min_k>[kK]))?(?![mMbB]\b|[ \t]*(?:million|billion|mio|mrd)\b)"
        rf"(?:[ \t]*(?:-|–|—|\bto\b)[ \t]*(?:(?P<cur2>{prefix_cur})[ \t]*)?"
        rf"(?P<max>{_NUM})(?:[ \t]*(?P<max_k>[kK]))?(?![mMbB]\b|[ \t]*(?:million|billion|mio|mrd)\b))?",
        re.IGNORECASE,
    )
    # Suffix: "70,000 - 85,000 EUR", "70.000€ - 85.000€", "65k-80k GBP", "80.000 €".
    suffix_re = re.compile(
        rf"(?<![\d.,£€$])"
        rf"(?P<min>{_NUM})(?:[ \t]*(?P<min_k>[kK]))?"
        rf"(?:[ \t]*(?:(?P<cur2>{suffix_cur})[ \t]*)?(?:-|–|—|\bto\b)[ \t]*(?P<max>{_NUM})(?:[ \t]*(?P<max_k>[kK]))?)?"
        rf"[ \t]*(?P<cur>{suffix_cur})",
        re.IGNORECASE,
    )
    return prefix_re, suffix_re


_PERIOD_PATTERNS: tuple[tuple[SalaryPeriod, re.Pattern[str]], ...] = (
    (
        "hourly",
        re.compile(
            r"^\s*(?:/\s*(?:hr|hour|h)\b|\b(?:per\s+hour|an\s+hour|hourly|p/h)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "daily",
        re.compile(
            r"^\s*(?:/\s*(?:day|d)\b|\b(?:per\s+day|a\s+day|daily|day\s+rate|p/d)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "monthly",
        re.compile(
            r"^\s*(?:/\s*(?:mo|month|monat)\b|\b(?:per\s+month|a\s+month|monthly|pro\s+monat|p/m)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "annual",
        re.compile(
            r"^\s*(?:/\s*(?:yr|year|annum|jahr)\b"
            r"|\b(?:per\s+year|a\s+year|per\s+annum|annually|yearly|pro\s+jahr|ote|pa)\b"
            r"|\bp\.a\.(?!\w))",
            re.IGNORECASE,
        ),
    ),
)

# Non-salary company/financial figures rejected across the whole sentence.
_HARD_NON_SALARY_CONTEXT_RE = re.compile(
    r"\b(?:"
    r"raised|funding|series\s+[a-f]|seed\s+round|valuation|revenue|arr|mrr|aum|turnover|gmv"
    r"|market\s+cap|deal\s+size|acv|million|billion|customers|users|downloads"
    r"|worth\s+of|grant|equity\s+worth|shares\s+worth"
    r")\b",
    re.IGNORECASE,
)

# Perks/allowances/quotas scoped to the immediate clause so a benefits list
# following "Salary: £80,000 - £100,000 + private health insurance" still parses.
_PERK_CONTEXT_RE = re.compile(
    r"\b(?:"
    r"budget|learning\s+budget|training\s+budget|education\s+budget"
    r"|equipment\s+budget|home\s+office\s+budget|stipend|allowance|relocation"
    r"|sign(?:ing|-on)\s+bonus|referral\s+bonus|wellness|voucher|insurance|coverage"
    r"|quota|sales\s+target"
    r")\b",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"[\n.!?;]")
_SALARY_CLAUSE_SPLIT_RE = re.compile(r"[\n.!?;,+]|\b(?:plus|and)\b", re.IGNORECASE)
_RANGE_PLUS_SPLIT_RE = re.compile(r"[\n.!?;+]|\bplus\b", re.IGNORECASE)

_SALARY_HINT_BEFORE_RE = re.compile(
    r"\b(?:salary|compensation|pay|package|remuneration|base|ote|rate|day\s+rate|hourly\s+rate|gehalt|vergütung)\b",
    re.IGNORECASE,
)


def default_currency_for_country(country_code: str | None) -> str | None:
    """Return the primary ISO-4217 currency code for an ISO-2 country code, if known."""
    if not country_code:
        return None
    return _COUNTRY_DEFAULT_CURRENCY.get(country_code.strip().upper())


def annualize_salary(
    amount: float,
    period: SalaryPeriod,
    *,
    hours_per_week: int = 40,
    workdays_per_year: int = 260,
) -> float:
    """Convert a salary amount from hourly, daily, monthly, or annual to annual."""
    if not math.isfinite(amount) or amount < 0:
        raise ValueError("amount must be a finite non-negative number.")
    if period == "hourly":
        return amount * hours_per_week * 52
    if period == "daily":
        return amount * workdays_per_year
    if period == "monthly":
        return amount * 12
    return amount


def normalize_salary_to_usd(
    *,
    salary_min: float | None,
    salary_max: float | None,
    salary_currency: str | None,
    salary_period: SalaryPeriod | None,
    fx_rates: Mapping[str, float] | None = None,
) -> tuple[float | None, float | None, float | None]:
    """Convert native salary bounds into standardized annual USD (min, max, mid).

    Returns (None, None, None) when currency, period, amounts, or FX rate are missing.
    """
    if (salary_min is None and salary_max is None) or not salary_currency or not salary_period:
        return None, None, None

    rates = fx_rates if fx_rates is not None else DEFAULT_FX_RATES_TO_USD
    rate = rates.get(salary_currency.strip().upper())
    if rate is None or not math.isfinite(rate) or rate <= 0:
        return None, None, None

    usd_min: float | None = None
    usd_max: float | None = None

    if salary_min is not None and math.isfinite(salary_min) and salary_min >= 0:
        usd_min = round(annualize_salary(salary_min, salary_period) * rate, 2)
    if salary_max is not None and math.isfinite(salary_max) and salary_max >= 0:
        usd_max = round(annualize_salary(salary_max, salary_period) * rate, 2)

    if usd_min is None and usd_max is None:
        return None, None, None
    if usd_min is not None and usd_max is not None and usd_min > usd_max:
        usd_min, usd_max = usd_max, usd_min

    if usd_min is not None and usd_max is not None:
        usd_mid = round((usd_min + usd_max) / 2.0, 2)
    else:
        usd_mid = usd_min if usd_min is not None else usd_max

    return usd_min, usd_max, usd_mid


def _resolve_currency(
    raw_cur: str,
    *,
    default_currency: str | None = None,
    allowed_codes: frozenset[str] | None = None,
) -> str | None:
    cleaned = raw_cur.strip().casefold()
    if cleaned == "$" and default_currency in {"CAD", "AUD", "NZD", "SGD", "HKD"}:
        return default_currency
    if cleaned in _SYMBOL_TO_CURRENCY:
        return _SYMBOL_TO_CURRENCY[cleaned]
    upper = raw_cur.strip().upper()
    allowed = allowed_codes if allowed_codes is not None else frozenset(DEFAULT_FX_RATES_TO_USD)
    if upper in allowed:
        return upper
    return None


def _parse_number(raw: str, *, has_k: bool) -> float | None:
    """Parse US/UK (65,000.50) and European (70.000,50) salary numbers."""
    text = raw.strip()
    if not text:
        return None

    # European thousands separator with optional comma decimal: "70.000" or "70.000,50".
    if not has_k and re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?", text):
        text = text.replace(".", "").replace(",", ".")
    elif not has_k and re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?", text):
        text = text.replace(",", "")
    elif "," in text and "." not in text:
        # e.g., "65,5k" -> 65.5k or "5500,50" -> 5500.50
        text = text.replace(",", ".")
    else:
        text = text.replace(",", "")

    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value * 1000.0 if has_k else value


def _detect_period(after_text: str, before_text: str) -> SalaryPeriod | None:
    for period, pattern in _PERIOD_PATTERNS:
        if pattern.search(after_text):
            return period
    # Check immediate preceding label (e.g., "Day rate: £550", "Hourly rate: $85").
    tail = before_text[-30:]
    if re.search(r"\b(?:day\s+rate|daily\s+rate)\s*:?\s*$", tail, re.IGNORECASE):
        return "daily"
    if re.search(r"\b(?:hourly\s+rate|per\s+hour)\s*:?\s*$", tail, re.IGNORECASE):
        return "hourly"
    if re.search(r"\b(?:monthly\s+salary|per\s+month)\s*:?\s*$", tail, re.IGNORECASE):
        return "monthly"
    return None


def _evaluate_match(
    match: re.Match[str],
    text: str,
    *,
    fx_rates: Mapping[str, float],
    default_currency: str | None,
    allowed_codes: frozenset[str],
) -> tuple[int, ExtractedSalary] | None:
    cur_raw = match.group("cur")
    cur2_raw = match.groupdict().get("cur2")
    currency = _resolve_currency(
        cur_raw, default_currency=default_currency, allowed_codes=allowed_codes
    )
    if currency is None:
        return None
    if cur2_raw:
        cur2 = _resolve_currency(
            cur2_raw, default_currency=default_currency, allowed_codes=allowed_codes
        )
        if cur2 is not None and cur2 != currency:
            return None

    min_raw = match.group("min")
    max_raw = match.group("max")
    min_k = bool(match.group("min_k"))
    max_k = bool(match.group("max_k"))

    # Handle shorthand ranges like "£60 - £75k" or "$120-150k".
    if max_raw and max_k and not min_k:
        raw_min_probe = _parse_number(min_raw, has_k=False)
        if raw_min_probe is not None and raw_min_probe < 1000:
            min_k = True

    val_min = _parse_number(min_raw, has_k=min_k)
    val_max = _parse_number(max_raw, has_k=max_k) if max_raw else None
    if val_min is None:
        return None
    if val_max is not None:
        if val_min > val_max:
            val_min, val_max = val_max, val_min
        if val_max > val_min * MAX_RANGE_MULTIPLIER:
            return None

    before = text[max(0, match.start() - 65) : match.start()]
    after = text[match.end() : min(len(text), match.end() + 45)]
    sentence_before = _SENTENCE_SPLIT_RE.split(before)[-1]
    sentence_after = _SENTENCE_SPLIT_RE.split(after)[0]
    if _HARD_NON_SALARY_CONTEXT_RE.search(sentence_before) or _HARD_NON_SALARY_CONTEXT_RE.search(
        sentence_after
    ):
        return None

    has_salary_hint = bool(_SALARY_HINT_BEFORE_RE.search(sentence_before))
    if has_salary_hint:
        # When an explicit salary label precedes the figure, stop perk checks at
        # clause boundaries so trailing benefits ("+ health insurance", ", medical coverage")
        # do not discard the salary.
        perk_before = _SALARY_CLAUSE_SPLIT_RE.split(before)[-1]
        perk_after = _SALARY_CLAUSE_SPLIT_RE.split(after)[0]
    elif val_max is not None:
        # Unlabelled salary ranges can still be followed by "+ health insurance",
        # while avoiding splitting compound perks on "and" / ",".
        perk_before = _RANGE_PLUS_SPLIT_RE.split(before)[-1]
        perk_after = _RANGE_PLUS_SPLIT_RE.split(after)[0]
    else:
        # Unlabelled single figures check the whole sentence so compound perks like
        # "$20,000 learning and development budget" are rejected cleanly.
        perk_before = sentence_before
        perk_after = sentence_after

    if _PERK_CONTEXT_RE.search(perk_before) or _PERK_CONTEXT_RE.search(perk_after):
        return None

    period = _detect_period(after, before)
    has_explicit_period = period is not None

    rate = fx_rates.get(currency)
    if rate is None or rate <= 0:
        return None

    if period is None:
        # Without an explicit period unit, only accept figures clearly in annual salary range.
        approx_usd_min = val_min * rate
        if approx_usd_min < MIN_INFERRED_ANNUAL_USD:
            return None
        period = "annual"

    usd_min, usd_max, usd_mid = normalize_salary_to_usd(
        salary_min=val_min,
        salary_max=val_max,
        salary_currency=currency,
        salary_period=period,
        fx_rates=fx_rates,
    )
    if usd_mid is None:
        return None
    if usd_mid < MIN_EXTRACTED_ANNUAL_USD or usd_mid > MAX_EXTRACTED_ANNUAL_USD:
        return None
    if usd_min is not None and usd_min < MIN_EXTRACTED_ANNUAL_USD:
        return None
    if usd_max is not None and usd_max > MAX_EXTRACTED_ANNUAL_USD:
        return None

    # Prefer matches with explicit ranges, salary labels, and explicit periods.
    score = 0
    if val_max is not None:
        score += 3
    if has_salary_hint:
        score += 3
    if has_explicit_period:
        score += 2

    # Handle "up to £90,000" where a single figure is an upper cap.
    is_up_to = bool(re.search(r"\bup\s+to\s*$", before, re.IGNORECASE)) and val_max is None
    extracted = ExtractedSalary(
        salary_min=None if is_up_to else round(val_min, 2),
        salary_max=round(val_min, 2)
        if is_up_to
        else (round(val_max, 2) if val_max is not None else None),
        salary_currency=currency,
        salary_period=period,
        salary_source="extracted",
    )
    return score, extracted


def extract_salary_from_text(
    text: str,
    *,
    fx_rates: Mapping[str, float] | None = None,
    default_currency: str | None = None,
) -> ExtractedSalary | None:
    """Extract the highest-confidence salary mention from a posting's description text."""
    if not text:
        return None

    rates = fx_rates if fx_rates is not None else DEFAULT_FX_RATES_TO_USD
    codes = tuple(
        sorted(
            {
                code.strip().upper()
                for code in rates
                if isinstance(code, str) and len(code.strip()) == 3 and code.strip().isalpha()
            }
        )
    )
    allowed_codes = frozenset(codes)
    best: tuple[int, int, ExtractedSalary] | None = None

    for pattern in _salary_patterns(codes):
        for match in pattern.finditer(text):
            candidate = _evaluate_match(
                match,
                text,
                fx_rates=rates,
                default_currency=default_currency,
                allowed_codes=allowed_codes,
            )
            if candidate is None:
                continue
            score, extracted = candidate
            # Tie-break: higher score wins, then earlier mention in the posting.
            key = (score, -match.start())
            if best is None or key > (best[0], best[1]):
                best = (score, -match.start(), extracted)

    return best[2] if best is not None else None

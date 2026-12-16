"""Deterministic backfill helpers for location, work mode, experience, and seniority."""

import re

from schemas.jobs import SeniorityLevel, WorkMode

_COUNTRY_ALIASES: dict[str, str] = {
    "uk": "GB",
    "u.k.": "GB",
    "united kingdom": "GB",
    "great britain": "GB",
    "england": "GB",
    "scotland": "GB",
    "wales": "GB",
    "northern ireland": "GB",
    "gb": "GB",
    "germany": "DE",
    "deutschland": "DE",
    "de": "DE",
    "united states": "US",
    "united states of america": "US",
    "usa": "US",
    "u.s.a.": "US",
    "u.s.": "US",
    "us": "US",
    "france": "FR",
    "fr": "FR",
    "netherlands": "NL",
    "the netherlands": "NL",
    "holland": "NL",
    "nl": "NL",
    "spain": "ES",
    "españa": "ES",
    "es": "ES",
    "italy": "IT",
    "italia": "IT",
    "it": "IT",
    "switzerland": "CH",
    "schweiz": "CH",
    "suisse": "CH",
    "ch": "CH",
    "austria": "AT",
    "österreich": "AT",
    "at": "AT",
    "ireland": "IE",
    "ie": "IE",
    "poland": "PL",
    "polska": "PL",
    "pl": "PL",
    "sweden": "SE",
    "sverige": "SE",
    "se": "SE",
    "norway": "NO",
    "norge": "NO",
    "no": "NO",
    "denmark": "DK",
    "danmark": "DK",
    "dk": "DK",
    "finland": "FI",
    "fi": "FI",
    "portugal": "PT",
    "pt": "PT",
    "belgium": "BE",
    "be": "BE",
    "canada": "CA",
    "ca": "CA",
    "australia": "AU",
    "au": "AU",
    "new zealand": "NZ",
    "nz": "NZ",
    "singapore": "SG",
    "sg": "SG",
    "india": "IN",
    "in": "IN",
    "japan": "JP",
    "jp": "JP",
    "brazil": "BR",
    "brasil": "BR",
    "br": "BR",
    "czech republic": "CZ",
    "czechia": "CZ",
    "cz": "CZ",
    "israel": "IL",
    "il": "IL",
    "united arab emirates": "AE",
    "uae": "AE",
    "ae": "AE",
}

_US_STATE_CODES: frozenset[str] = frozenset(
    {
        "AL",
        "AK",
        "AZ",
        "AR",
        "CA",
        "CO",
        "CT",
        "DE",
        "DC",
        "FL",
        "GA",
        "HI",
        "ID",
        "IL",
        "IN",
        "IA",
        "KS",
        "KY",
        "LA",
        "ME",
        "MD",
        "MA",
        "MI",
        "MN",
        "MS",
        "MO",
        "MT",
        "NE",
        "NV",
        "NH",
        "NJ",
        "NM",
        "NY",
        "NC",
        "ND",
        "OH",
        "OK",
        "OR",
        "PA",
        "RI",
        "SC",
        "SD",
        "TN",
        "TX",
        "UT",
        "VT",
        "VA",
        "WA",
        "WV",
        "WI",
        "WY",
    }
)

_KNOWN_CITY_COUNTRIES: dict[str, tuple[str, str]] = {
    "london": ("London", "GB"),
    "manchester": ("Manchester", "GB"),
    "edinburgh": ("Edinburgh", "GB"),
    "bristol": ("Bristol", "GB"),
    "birmingham": ("Birmingham", "GB"),
    "leeds": ("Leeds", "GB"),
    "glasgow": ("Glasgow", "GB"),
    "cambridge": ("Cambridge", "GB"),
    "oxford": ("Oxford", "GB"),
    "belfast": ("Belfast", "GB"),
    "cardiff": ("Cardiff", "GB"),
    "berlin": ("Berlin", "DE"),
    "munich": ("Munich", "DE"),
    "münchen": ("Munich", "DE"),
    "hamburg": ("Hamburg", "DE"),
    "frankfurt": ("Frankfurt", "DE"),
    "cologne": ("Cologne", "DE"),
    "köln": ("Cologne", "DE"),
    "stuttgart": ("Stuttgart", "DE"),
    "düsseldorf": ("Düsseldorf", "DE"),
    "dusseldorf": ("Düsseldorf", "DE"),
    "paris": ("Paris", "FR"),
    "lyon": ("Lyon", "FR"),
    "amsterdam": ("Amsterdam", "NL"),
    "rotterdam": ("Rotterdam", "NL"),
    "utrecht": ("Utrecht", "NL"),
    "dublin": ("Dublin", "IE"),
    "zurich": ("Zurich", "CH"),
    "zürich": ("Zurich", "CH"),
    "geneva": ("Geneva", "CH"),
    "basel": ("Basel", "CH"),
    "vienna": ("Vienna", "AT"),
    "wien": ("Vienna", "AT"),
    "madrid": ("Madrid", "ES"),
    "barcelona": ("Barcelona", "ES"),
    "milan": ("Milan", "IT"),
    "rome": ("Rome", "IT"),
    "stockholm": ("Stockholm", "SE"),
    "copenhagen": ("Copenhagen", "DK"),
    "oslo": ("Oslo", "NO"),
    "helsinki": ("Helsinki", "FI"),
    "lisbon": ("Lisbon", "PT"),
    "warsaw": ("Warsaw", "PL"),
    "krakow": ("Krakow", "PL"),
    "kraków": ("Krakow", "PL"),
    "prague": ("Prague", "CZ"),
    "brussels": ("Brussels", "BE"),
    "toronto": ("Toronto", "CA"),
    "vancouver": ("Vancouver", "CA"),
    "montreal": ("Montreal", "CA"),
    "sydney": ("Sydney", "AU"),
    "melbourne": ("Melbourne", "AU"),
    "singapore": ("Singapore", "SG"),
    "new york": ("New York", "US"),
    "nyc": ("New York", "US"),
    "san francisco": ("San Francisco", "US"),
    "seattle": ("Seattle", "US"),
    "austin": ("Austin", "US"),
    "boston": ("Boston", "US"),
    "chicago": ("Chicago", "US"),
    "los angeles": ("Los Angeles", "US"),
    "denver": ("Denver", "US"),
    "atlanta": ("Atlanta", "US"),
    "miami": ("Miami", "US"),
    "dallas": ("Dallas", "US"),
    "houston": ("Houston", "US"),
    "washington": ("Washington", "US"),
    "dubai": ("Dubai", "AE"),
    "tel aviv": ("Tel Aviv", "IL"),
    "bengaluru": ("Bengaluru", "IN"),
    "bangalore": ("Bengaluru", "IN"),
    "tokyo": ("Tokyo", "JP"),
}

_NON_CITY_TOKENS: frozenset[str] = frozenset(
    {
        "remote",
        "hybrid",
        "onsite",
        "on-site",
        "worldwide",
        "global",
        "anywhere",
        "europe",
        "emea",
        "apac",
        "latam",
        "north america",
        "americas",
        "eu",
        "eea",
        "flexible",
        "multiple locations",
        "various",
        "homeoffice",
        "home office",
        "home-based",
        "home based",
    }
)

_LOCATION_PREFIX_NOISE_RE = re.compile(
    r"^(?:remote|hybrid|on-?site)\s*[-:/|]\s*",
    re.IGNORECASE,
)
_LOCATION_PARENS_RE = re.compile(r"\s*\(([^)]*)\)")

_HYBRID_LOCATION_RE = re.compile(r"\bhybrid\b|\bpart(?:ially)?\s+remote\b", re.IGNORECASE)
_REMOTE_LOCATION_RE = re.compile(
    r"\b(?:fully|100%|completely|entirely)\s+remote\b"
    r"|\bremote[- ]first\b|\bremote[- ]only\b|\bwork\s+from\s+(?:anywhere|home)\b|\bremote\b",
    re.IGNORECASE,
)
_HYBRID_DESC_RE = re.compile(
    r"\bhybrid\s+(?:work(?:ing)?|role|position|schedule|arrangement|policy|environment|setup|office)\b"
    r"|\b(?:work|working)\s+hybrid\b"
    r"|\b(?:work\s+mode|working\s+model|work\s+arrangement|arrangement|location)\s*:\s*hybrid\b"
    r"|\bhybrid\s*[:(]"
    r"|\b[1-4]\s*(?:to|-|–)\s*[2-4]\s*days?\s+(?:a|per)\s+week\s+in(?:\s+the)?\s+office\b"
    r"|\b[1-4]\s*days?\s+(?:a|per)\s+week\s+in(?:\s+the)?\s+office\b"
    r"|\bpart(?:ially)?\s+remote\b",
    re.IGNORECASE,
)
_REMOTE_DESC_RE = re.compile(
    r"\b(?:fully|100%|completely|entirely)\s+remote\b"
    r"|\bremote[- ]first\b"
    r"|\bremote[- ]only\b"
    r"|\bwork\s+from\s+(?:anywhere|home)\b"
    r"|\b(?:work\s+mode|working\s+model|work\s+arrangement|arrangement|location)\s*:\s*remote\b"
    r"|\bremote\s+(?:role|position|job|work(?:ing)?|opportunity|friendly|eligible)\b",
    re.IGNORECASE,
)
_ONSITE_RE = re.compile(
    r"\b(?:fully\s+)?(?:on-?site|in-?office|office[- ]based)\b"
    r"|\b5\s*days?\s+(?:a|per)\s+week\s+in(?:\s+the)?\s+office\b"
    r"|\bnot\s+remote\b|\bnon-?remote\b",
    re.IGNORECASE,
)

# Experience patterns carefully scoped to requirement phrasing, avoiding company history.
_YEARS_EXP_RE = re.compile(
    r"(?:(?:minimum(?:\s+of)?|at\s+least|min\.?)\s+)?"
    r"(?P<years>\d{1,2})\s*(?:\+|plus|\s*(?:-|–|to)\s*\d{1,2})?\s*"
    r"(?:years?|yrs?)(?:'s|'|\s+of)?\s+"
    r"(?:[A-Za-z-]+\s+){0,4}?"
    r"(?:experience|background|track\s+record|working\s+with|working\s+in|building|developing|engineering|leading|managing)",
    re.IGNORECASE,
)
_COMPANY_HISTORY_RE = re.compile(
    r"\b(?:founded|established|over\s+\d+\s+years?\s+(?:in\s+business|of\s+(?:history|innovation|excellence|serving|helping))|for\s+more\s+than\s+\d+\s+years?)\b",
    re.IGNORECASE,
)

_SENIORITY_TEXT_RULES: tuple[tuple[SeniorityLevel, re.Pattern[str]], ...] = (
    ("intern", re.compile(r"\b(?:internship|working\s+student|werkstudent)\b", re.IGNORECASE)),
    ("lead", re.compile(r"\b(?:principal|staff[- ]level|tech(?:nical)?\s+lead)\b", re.IGNORECASE)),
    (
        "senior",
        re.compile(
            r"\b(?:senior[- ]level|senior\s+(?:engineer|developer|role|position))\b", re.IGNORECASE
        ),
    ),
    ("mid", re.compile(r"\b(?:mid[- ]level|intermediate[- ]level)\b", re.IGNORECASE)),
    (
        "entry",
        re.compile(r"\b(?:entry[- ]level|junior[- ]level|new\s+grad(?:uate)?)\b", re.IGNORECASE),
    ),
)


def resolve_country_alias(value: str | None) -> str | None:
    """Resolve a country name or common alias (e.g. 'UK', 'Germany') to ISO-2 code."""
    if not value or not value.strip():
        return None
    return _COUNTRY_ALIASES.get(value.strip().casefold())


def _resolve_country_from_parts(parts: list[str]) -> str | None:
    """Resolve ISO-2 country from right-to-left segments, skipping ambiguous state/country codes."""
    for idx in range(len(parts) - 1, -1, -1):
        part = parts[idx]
        lowered = part.casefold()
        is_country = lowered in _COUNTRY_ALIASES
        is_state = len(part) == 2 and part.upper() in _US_STATE_CODES and idx > 0
        if is_country and is_state:
            continue
        if is_country:
            return _COUNTRY_ALIASES[lowered]
        if is_state:
            return "US"
    return None


def parse_city_and_country(
    location: str | None,
    *,
    existing_city: str | None = None,
    existing_country_code: str | None = None,
) -> tuple[str | None, str | None]:
    """Extract canonical (city, ISO-2 country_code) from a free-text location string.

    Preserves non-empty existing_city / existing_country_code values when present.
    """
    city = existing_city.strip() if existing_city and existing_city.strip() else None
    country = (
        existing_country_code.strip().upper()
        if existing_country_code and existing_country_code.strip()
        else None
    )

    if not location or not location.strip():
        return city, country

    raw_stripped = location.strip()
    paren_segments = [
        seg.strip()
        for group in _LOCATION_PARENS_RE.findall(raw_stripped)
        for seg in re.split(r"[,/|]|\s+-\s+", group)
        if seg.strip()
    ]
    cleaned = _LOCATION_PARENS_RE.sub("", raw_stripped)
    cleaned = _LOCATION_PREFIX_NOISE_RE.sub("", cleaned).strip()
    parts = [p.strip() for p in re.split(r"[,/|]|\s+-\s+", cleaned) if p.strip()] if cleaned else []

    # 1. Known major cities set the city, but the country still comes from
    #    explicit segments below so "Cambridge, MA, USA" is US, not GB.
    known_country_fallback: str | None = None
    for part in parts:
        known = _KNOWN_CITY_COUNTRIES.get(part.casefold())
        if known is not None:
            known_city, known_country = known
            if city is None:
                city = known_city
            known_country_fallback = known_country
            break

    # 2. Resolve country_code from right-to-left segments (most specific region last),
    #    falling back to parenthesized geography (e.g. "Remote (UK)") and known city.
    if country is None:
        country = _resolve_country_from_parts(parts)
        if country is None and paren_segments:
            country = _resolve_country_from_parts(paren_segments)
        if country is None:
            country = known_country_fallback

    # 3. Fallback: first segment is likely a city if it is not a country, state code, or remote tag.
    if city is None and parts:
        first = parts[0]
        first_lower = first.casefold()
        if (
            first_lower not in _NON_CITY_TOKENS
            and first_lower not in _COUNTRY_ALIASES
            and not (len(first) == 2 and first.upper() in _US_STATE_CODES)
            and any(ch.isalpha() for ch in first)
            and len(first) <= 64
        ):
            city = first

    return city, country


def extract_work_mode_from_text(
    description_text: str,
    *,
    location: str | None = None,
) -> WorkMode:
    """Infer WorkMode from location and description text when source metadata is unknown."""
    if location and location.strip():
        if _HYBRID_LOCATION_RE.search(location):
            return "hybrid"
        if _ONSITE_RE.search(location):
            return "onsite"
        if _REMOTE_LOCATION_RE.search(location):
            return "remote"

    if not description_text:
        return "unknown"
    # Description prose uses work-arrangement phrasing so technical terms like
    # "hybrid cloud" or "remote servers" do not misclassify postings.
    if _HYBRID_DESC_RE.search(description_text):
        return "hybrid"
    if _ONSITE_RE.search(description_text):
        return "onsite"
    if _REMOTE_DESC_RE.search(description_text):
        return "remote"
    return "unknown"


def extract_min_years_experience(description_text: str) -> int | None:
    """Extract the primary minimum years of experience required by a posting."""
    if not description_text:
        return None

    candidates: list[int] = []
    for match in _YEARS_EXP_RE.finditer(description_text):
        # Scope company-history check to the same sentence so an adjacent sentence
        # ("Founded 25 years ago! Seeking 4+ years experience.") does not suppress matches.
        before = description_text[max(0, match.start() - 60) : match.start()]
        after = description_text[match.end() : min(len(description_text), match.end() + 40)]
        sentence_before = re.split(r"[.!?\n]", before)[-1]
        sentence_after = re.split(r"[.!?\n]", after)[0]
        sentence_window = f"{sentence_before}{match.group(0)}{sentence_after}"
        if _COMPANY_HISTORY_RE.search(sentence_window):
            continue
        years = int(match.group("years"))
        if 0 <= years <= 25:
            candidates.append(years)

    if not candidates:
        return None
    # Range lower bounds (e.g. "3-5 years" -> 3) are already captured per match;
    # across multiple requirements (e.g. "6+ yrs backend, 1+ yr K8s"), take the headline max.
    return max(candidates)


def infer_seniority_from_text(
    description_text: str,
    *,
    min_years: int | None = None,
) -> SeniorityLevel:
    """Infer SeniorityLevel from experience thresholds first, then explicit JD cues."""
    if min_years is not None:
        if min_years <= 1:
            return "entry"
        if min_years <= 4:
            return "mid"
        if min_years <= 8:
            return "senior"
        return "lead"

    if description_text:
        for level, pattern in _SENIORITY_TEXT_RULES:
            if pattern.search(description_text):
                return level

    return "unknown"

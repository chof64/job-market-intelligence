"""Deterministic normalization helpers for job-board payloads."""

import hashlib
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from html.parser import HTMLParser

from schemas.jobs import EmploymentType, SeniorityLevel, WorkMode

_WHITESPACE_RE = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_GENDER_TAG_RE = re.compile(
    r"\s*[\(\[](?:[mwdgfxf]\s*[/|,-]\s*){1,2}[mwdgfxf](?:\s*[/|,-]\s*[mwdgfxf])?[\)\]]"
    r"|\s*[\(\[]all genders[\)\]]",
    re.IGNORECASE,
)
_CPP_RE = re.compile(r"(?<!\w)c\+\+(?!\+)", re.IGNORECASE)
_SHARP_LANG_RE = re.compile(r"(?<!\w)([cf])#(?!#)", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^\w\s]+", re.UNICODE)

_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tr",
        "ul",
    }
)
_SKIP_TAGS = frozenset({"script", "style", "noscript"})


class _PlainTextHTMLParser(HTMLParser):
    """Lightweight stdlib HTML-to-plain-text converter."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _ = attrs
        lowered = tag.lower()
        if lowered in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if lowered == "li":
            self._parts.append("\n- ")
        elif lowered in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if lowered in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts).replace("\xa0", " ")
        lines = [_WHITESPACE_RE.sub(" ", line).strip() for line in raw.splitlines()]
        joined = "\n".join(lines)
        return _BLANK_LINES_RE.sub("\n\n", joined).strip()


def html_to_text(raw: str | None) -> str:
    """Strip HTML tags and normalize whitespace into clean plain text."""
    if not raw:
        return ""
    parser = _PlainTextHTMLParser()
    parser.feed(raw)
    parser.close()
    return parser.get_text()


def strip_gender_tags(value: str) -> str:
    """Remove job-ad gender tags like "(m/w/d)" or "(all genders)" from text."""
    return _GENDER_TAG_RE.sub("", value)


def _normalize_key_part(value: str | None, *, strip_gender_tags: bool = False) -> str:
    """Normalize a string for deterministic cross-source fingerprinting."""
    if not value:
        return ""
    text = value.strip()
    if strip_gender_tags:
        text = _GENDER_TAG_RE.sub("", text)
    text = _CPP_RE.sub("cpp", text)
    text = _SHARP_LANG_RE.sub(r"\1sharp", text)
    text = _NON_ALNUM_RE.sub(" ", text.casefold())
    return " ".join(text.split())


def compute_posting_fingerprint(
    *,
    company_name: str,
    title: str,
    location: str | None,
    work_mode: WorkMode = "unknown",
    description_text: str = "",
) -> str:
    """Compute a deterministic SHA-256 fingerprint for cross-source deduplication.

    Uses normalized (company, title, location). When location is missing, folds
    in work_mode and a normalized prefix of description_text so distinct roles
    at the same company without a location field do not falsely collapse.
    """
    company_key = _normalize_key_part(company_name)
    title_key = _normalize_key_part(title, strip_gender_tags=True)
    location_key = _normalize_key_part(location)

    if location_key:
        basis = f"{company_key}|{title_key}|{location_key}"
    else:
        desc_prefix = _normalize_key_part(description_text)[:160]
        basis = f"{company_key}|{title_key}|noloc|{work_mode}|{desc_prefix}"

    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def normalize_work_mode(
    *,
    remote: bool | None = None,
    hybrid: bool | None = None,
    labels: Iterable[str] = (),
) -> WorkMode:
    """Map source remote/hybrid booleans and labels onto canonical WorkMode."""
    if hybrid is True:
        return "hybrid"

    combined = " ".join(label.casefold() for label in labels if label)
    if _contains_token(combined, "hybrid"):
        return "hybrid"
    if remote is True:
        return "remote"
    if any(
        _contains_token(combined, token)
        for token in ("non-remote", "not remote", "no remote", "on-site", "onsite", "in-office")
    ):
        return "onsite"
    if any(_contains_token(combined, token) for token in ("remote", "homeoffice", "home office")):
        return "remote"

    if remote is False:
        return "onsite"
    return "unknown"


_EMPLOYMENT_RULES: tuple[tuple[EmploymentType, tuple[str, ...]], ...] = (
    (
        "internship",
        ("internship", "intern", "praktikum", "werkstudent", "working student", "student"),
    ),
    (
        "freelance",
        ("freelancer", "freelance", "selbstständig", "selbststaendig", "independent contractor"),
    ),
    (
        "contract",
        (
            "fixed term",
            "fixed-term",
            "temporary",
            "befristet",
            "befristeter",
            "befristete",
            "cdd",
        ),
    ),
    (
        "part_time",
        ("part-time", "part time", "parttime", "teilzeit", "temps partiel"),
    ),
    (
        "full_time",
        (
            "full-time",
            "full time",
            "fulltime",
            "vollzeit",
            "permanent",
            "unbefristet",
            "unbefristeter",
            "unbefristete",
            "indefinite",
            "cdi",
            "temps plein",
        ),
    ),
    (
        "contract",
        ("contract", "contractor"),
    ),
)


def _contains_token(haystack: str, needle: str) -> bool:
    """Match a keyword or phrase on word boundaries inside a lowercased string."""
    return bool(re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", haystack))


def normalize_employment_type(labels: Iterable[str]) -> EmploymentType:
    """Map multilingual job-type labels onto a canonical EmploymentType."""
    cleaned = [label.strip().casefold() for label in labels if label and label.strip()]
    if not cleaned:
        return "unknown"
    haystack = " | ".join(cleaned)
    for canonical, patterns in _EMPLOYMENT_RULES:
        if any(_contains_token(haystack, pattern) for pattern in patterns):
            return canonical
    return "unknown"


_SENIORITY_LABEL_RULES: tuple[tuple[SeniorityLevel, tuple[str, ...]], ...] = (
    ("intern", ("intern", "internship", "praktikum", "werkstudent", "working student")),
    ("executive", ("executive", "vp", "vice president", "chief", "c-level", "director")),
    ("lead", ("principal", "staff", "tech lead", "team lead", "lead", "head of")),
    ("senior", ("mid-senior", "senior", "sr", "experienced", "berufserfahren")),
    ("mid", ("mid", "mid-level", "intermediate", "professional")),
    ("entry", ("entry", "entry-level", "junior", "jr", "graduate", "berufseinstieg")),
)

_SENIORITY_TITLE_RULES: tuple[tuple[SeniorityLevel, tuple[str, ...]], ...] = (
    ("intern", ("intern", "internship", "working student", "werkstudent")),
    ("executive", ("chief", "cto", "ceo", "cfo", "vp", "vice president", "director")),
    (
        "lead",
        (
            "principal",
            "staff engineer",
            "staff software",
            "staff developer",
            "staff backend",
            "staff frontend",
            "staff full-stack",
            "staff fullstack",
            "staff data",
            "staff platform",
            "staff security",
            "staff ml",
            "staff ai",
            "staff designer",
            "staff product",
            "tech lead",
            "team lead",
            "head of",
            "lead",
        ),
    ),
    ("senior", ("senior", "sr")),
    ("mid", ("mid", "mid-level", "midlevel", "intermediate")),
    ("entry", ("junior", "jr", "entry level", "entry-level", "graduate")),
)


def normalize_seniority(
    labels: Iterable[str],
    *,
    title: str | None = None,
) -> SeniorityLevel:
    """Map source experience labels (with title fallback) onto SeniorityLevel."""
    cleaned = [label.strip().casefold() for label in labels if label and label.strip()]
    if cleaned:
        haystack = " | ".join(cleaned)
        for canonical, patterns in _SENIORITY_LABEL_RULES:
            if any(_contains_token(haystack, pattern) for pattern in patterns):
                return canonical

    if title:
        title_lower = title.casefold()
        for canonical, patterns in _SENIORITY_TITLE_RULES:
            if any(_contains_token(title_lower, pattern) for pattern in patterns):
                return canonical

    return "unknown"


def parse_unix_timestamp(value: float | str | None) -> datetime | None:
    """Convert Unix epoch seconds or milliseconds into a UTC datetime."""
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if numeric <= 0:
        return None
    # Distinguish millisecond timestamps (e.g. Lever) from second timestamps.
    if numeric > 1e11:
        numeric /= 1000.0
    try:
        return datetime.fromtimestamp(numeric, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None

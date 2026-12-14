"""Unified Pydantic schemas for normalized job postings and ingestion runs."""

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

WorkMode = Literal["remote", "hybrid", "onsite", "unknown"]
EmploymentType = Literal[
    "full_time",
    "part_time",
    "contract",
    "freelance",
    "internship",
    "unknown",
]
SeniorityLevel = Literal[
    "intern",
    "entry",
    "mid",
    "senior",
    "lead",
    "executive",
    "unknown",
]
SalaryPeriod = Literal["hourly", "monthly", "annual"]
IngestionRunStatus = Literal["running", "completed", "failed"]
ScheduleStatus = Literal["idle", "running", "failed"]


def _clean_optional_str(value: str | None) -> str | None:
    """Trim whitespace and convert blank strings to None."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


class SourceDescriptor(BaseModel):
    """Static metadata describing a configured job-board feed."""

    source: str = Field(min_length=1, max_length=64)
    source_key: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=128)
    attribution_url: str = Field(min_length=1, max_length=512)
    supports_incremental: bool = True


class SourceRef(BaseModel):
    """Per-source provenance preserved when cross-source duplicates merge."""

    source: str
    source_key: str
    external_id: str
    url: str
    attribution_url: str | None = None


class NormalizedJobPosting(BaseModel):
    """Canonical job-posting representation shared across all board adapters."""

    source: str = Field(min_length=1)
    source_key: str = Field(min_length=1)
    external_id: str = Field(min_length=1)
    fingerprint: str = Field(min_length=16, max_length=64)

    title: str = Field(min_length=1)
    company_name: str = Field(min_length=1)
    description_text: str = ""
    url: str = Field(min_length=1)
    apply_url: str | None = None

    location: str | None = None
    city: str | None = None
    country_code: str | None = Field(default=None, max_length=2)
    work_mode: WorkMode = "unknown"

    employment_type: EmploymentType = "unknown"
    seniority: SeniorityLevel = "unknown"
    department: str | None = None
    tags: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)

    salary_min: float | None = Field(default=None, ge=0)
    salary_max: float | None = Field(default=None, ge=0)
    salary_currency: str | None = Field(default=None, max_length=3)
    salary_period: SalaryPeriod | None = None

    posted_at: datetime | None = None
    source_refs: dict[str, SourceRef] = Field(default_factory=dict)
    raw_metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("title", "company_name", "url", "source", "source_key", "external_id")
    @classmethod
    def _strip_required_str(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Field must not be blank.")
        return stripped

    @field_validator("apply_url", "location", "city", "department")
    @classmethod
    def _strip_optional_str(cls, value: str | None) -> str | None:
        return _clean_optional_str(value)

    @field_validator("country_code")
    @classmethod
    def _normalize_country_code(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_str(value)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if len(upper) != 2 or not upper.isalpha():
            raise ValueError("country_code must be a 2-letter ISO-3166-1 alpha-2 code.")
        return upper

    @field_validator("salary_currency")
    @classmethod
    def _normalize_currency(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_str(value)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if len(upper) != 3 or not upper.isalpha():
            raise ValueError("salary_currency must be a 3-letter ISO-4217 currency code.")
        return upper

    @field_validator("posted_at")
    @classmethod
    def _normalize_posted_at(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @field_validator("tags", "skills")
    @classmethod
    def _clean_string_list(cls, values: list[str]) -> list[str]:
        seen: set[str] = set()
        cleaned: list[str] = []
        for item in values:
            trimmed = item.strip()
            if not trimmed:
                continue
            key = trimmed.casefold()
            if key not in seen:
                seen.add(key)
                cleaned.append(trimmed)
        return cleaned

    @model_validator(mode="after")
    def _finalize_defaults(self) -> "NormalizedJobPosting":
        if (
            self.salary_min is not None
            and self.salary_max is not None
            and self.salary_min > self.salary_max
        ):
            self.salary_min, self.salary_max = self.salary_max, self.salary_min
        if self.source_key not in self.source_refs:
            self.source_refs = {
                **self.source_refs,
                self.source_key: SourceRef(
                    source=self.source,
                    source_key=self.source_key,
                    external_id=self.external_id,
                    url=self.url,
                ),
            }
        return self


class IngestionScheduleState(BaseModel):
    """Persisted per-source cron state that survives process restarts."""

    source_key: str
    source: str
    status: ScheduleStatus = "idle"
    last_started_at: datetime | None = None
    last_finished_at: datetime | None = None
    last_success_at: datetime | None = None
    next_run_at: datetime
    newest_posted_at: datetime | None = None
    consecutive_failures: int = 0
    last_run_id: int | None = None
    last_error: str | None = None
    updated_at: datetime | None = None


class IngestionRunResult(BaseModel):
    """Outcome of one ingestion attempt for a single source."""

    run_id: int | None = None
    source: str
    source_key: str
    status: Literal["completed", "failed", "skipped"]
    pages_fetched: int = 0
    jobs_fetched: int = 0
    jobs_upserted: int = 0
    newest_posted_at: datetime | None = None
    next_run_at: datetime | None = None
    error_message: str | None = None

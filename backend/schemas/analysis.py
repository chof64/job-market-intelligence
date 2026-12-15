"""Pydantic schemas for job-posting enrichment, FX normalization, and analysis runs."""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from schemas.jobs import EmploymentType, SalaryPeriod, ScheduleStatus, SeniorityLevel, WorkMode

RoleFamily = Literal[
    "software_engineering",
    "backend_engineering",
    "frontend_engineering",
    "fullstack_engineering",
    "mobile_engineering",
    "data_engineering",
    "data_science_ml",
    "ai_engineering",
    "data_analytics",
    "devops_platform",
    "security_engineering",
    "qa_testing",
    "embedded_systems",
    "engineering_management",
    "product_management",
    "design_ux",
    "sales_gtm",
    "marketing",
    "customer_success",
    "finance_ops",
    "hr_recruiting",
    "other",
]

SalarySource = Literal["structured", "extracted"]
AnalysisRunStatus = Literal["running", "completed", "failed"]


class JobPostingForEnrichment(BaseModel):
    """Minimal job_postings projection fetched for deterministic enrichment."""

    id: int
    title: str
    company_name: str
    description_text: str = ""
    location: str | None = None
    city: str | None = None
    country_code: str | None = None
    work_mode: WorkMode = "unknown"
    employment_type: EmploymentType = "unknown"
    seniority: SeniorityLevel = "unknown"
    tags: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    salary_period: SalaryPeriod | None = None
    salary_source: SalarySource | None = None


class ExtractedSalary(BaseModel):
    """Salary tuple extracted from a posting's text or structured fields."""

    salary_min: float | None = Field(default=None, ge=0)
    salary_max: float | None = Field(default=None, ge=0)
    salary_currency: str = Field(min_length=3, max_length=3)
    salary_period: SalaryPeriod
    salary_source: SalarySource

    @field_validator("salary_currency")
    @classmethod
    def _uppercase_currency(cls, value: str) -> str:
        upper = value.strip().upper()
        if len(upper) != 3 or not upper.isalpha():
            raise ValueError("salary_currency must be a 3-letter ISO-4217 currency code.")
        return upper


class PostingEnrichmentUpdate(BaseModel):
    """Deterministic enrichment payload persisted back onto job_postings."""

    posting_id: int
    skills: list[str] = Field(default_factory=list)
    role_family: RoleFamily = "other"
    city: str | None = None
    country_code: str | None = None
    work_mode: WorkMode = "unknown"
    seniority: SeniorityLevel = "unknown"
    min_years_experience: int | None = Field(default=None, ge=0, le=30)
    salary_min: float | None = Field(default=None, ge=0)
    salary_max: float | None = Field(default=None, ge=0)
    salary_currency: str | None = None
    salary_period: SalaryPeriod | None = None
    salary_source: SalarySource | None = None
    salary_annual_usd_min: float | None = Field(default=None, ge=0)
    salary_annual_usd_max: float | None = Field(default=None, ge=0)
    salary_annual_usd_mid: float | None = Field(default=None, ge=0)
    enrichment_version: int = Field(ge=1)
    needs_llm_augmentation: bool = False


class FxRate(BaseModel):
    """One currency-to-USD conversion rate (1 unit of currency_code = rate_to_usd USD)."""

    currency_code: str = Field(min_length=3, max_length=3)
    rate_to_usd: float = Field(gt=0)
    source: str = Field(min_length=1)
    as_of_date: date
    fetched_at: datetime | None = None

    @field_validator("currency_code")
    @classmethod
    def _normalize_code(cls, value: str) -> str:
        upper = value.strip().upper()
        if len(upper) != 3 or not upper.isalpha():
            raise ValueError("currency_code must be a 3-letter ISO-4217 code.")
        return upper


class AnalysisScheduleState(BaseModel):
    """Persisted per-job analysis cron state that survives process restarts."""

    job_key: str
    status: ScheduleStatus = "idle"
    last_started_at: datetime | None = None
    last_finished_at: datetime | None = None
    last_success_at: datetime | None = None
    next_run_at: datetime
    consecutive_failures: int = 0
    last_run_id: int | None = None
    last_error: str | None = None
    updated_at: datetime | None = None


class AnalysisRunResult(BaseModel):
    """Outcome of one analysis or enrichment job run."""

    run_id: int | None = None
    job_key: str
    status: Literal["completed", "failed", "skipped"]
    rows_scanned: int = 0
    rows_updated: int = 0
    batches_processed: int = 0
    next_run_at: datetime | None = None
    error_message: str | None = None

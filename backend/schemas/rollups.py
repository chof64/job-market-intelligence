"""Pydantic schemas for precomputed market rollups, snapshots, and outlook signals."""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

HiringOutlook = Literal["favourable", "competitive", "hard_to_fill", "insufficient_data"]
ConfidenceLevel = Literal["High", "Medium", "Low"]


class MarketSnapshotDaily(BaseModel):
    """One daily precomputed market snapshot for a (country_code, role_family) slice."""

    snapshot_date: date
    country_code: str = Field(min_length=1)
    role_family: str = Field(min_length=1)
    active_postings: int = Field(default=0, ge=0)
    new_postings_7d: int = Field(default=0, ge=0)
    new_postings_30d: int = Field(default=0, ge=0)
    expired_postings_7d: int = Field(default=0, ge=0)
    unique_employers: int = Field(default=0, ge=0)
    remote_count: int = Field(default=0, ge=0)
    hybrid_count: int = Field(default=0, ge=0)
    onsite_count: int = Field(default=0, ge=0)
    unknown_work_mode_count: int = Field(default=0, ge=0)
    seniority_counts: dict[str, int] = Field(default_factory=dict)
    salary_disclosed_count: int = Field(default=0, ge=0)
    salary_extracted_count: int = Field(default=0, ge=0)
    salary_disclosure_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    salary_usd_p25: float | None = Field(default=None, ge=0)
    salary_usd_median: float | None = Field(default=None, ge=0)
    salary_usd_p75: float | None = Field(default=None, ge=0)
    median_days_open: float | None = Field(default=None, ge=0)
    hiring_outlook: HiringOutlook = "insufficient_data"
    hiring_outlook_reason: str = ""
    source_attributions: list[dict[str, str]] = Field(default_factory=list)
    computed_at: datetime | None = None


class MarketSkillStat(BaseModel):
    """Rolling demand, trend velocity, and USD pay benchmark for one skill in a slice."""

    country_code: str = Field(min_length=1)
    role_family: str = Field(min_length=1)
    skill: str = Field(min_length=1)
    skill_category: str | None = None
    posting_count: int = Field(default=0, ge=0)
    total_slice_postings: int = Field(default=0, ge=0)
    share_of_postings: float = Field(default=0.0, ge=0.0, le=1.0)
    recent_7d_count: int = Field(default=0, ge=0)
    prev_7d_count: int = Field(default=0, ge=0)
    trend_delta_pct: float | None = None
    remote_share: float = Field(default=0.0, ge=0.0, le=1.0)
    salary_sample_size: int = Field(default=0, ge=0)
    salary_usd_p25: float | None = Field(default=None, ge=0)
    salary_usd_median: float | None = Field(default=None, ge=0)
    salary_usd_p75: float | None = Field(default=None, ge=0)
    computed_at: datetime | None = None


class MarketSkillPair(BaseModel):
    """Co-occurrence relationship between two canonical skills in a market slice."""

    country_code: str = Field(min_length=1)
    role_family: str = Field(min_length=1)
    skill_a: str = Field(min_length=1)
    skill_b: str = Field(min_length=1)
    co_posting_count: int = Field(default=0, ge=0)
    jaccard_similarity: float = Field(default=0.0, ge=0.0, le=1.0)
    prob_b_given_a: float = Field(default=0.0, ge=0.0, le=1.0)
    prob_a_given_b: float = Field(default=0.0, ge=0.0, le=1.0)
    computed_at: datetime | None = None


class MarketEmployerStat(BaseModel):
    """Employer hiring volume, concentration, and top skills in a market slice."""

    country_code: str = Field(min_length=1)
    role_family: str = Field(min_length=1)
    company_name: str = Field(min_length=1)
    active_postings: int = Field(default=0, ge=0)
    new_postings_30d: int = Field(default=0, ge=0)
    share_of_slice: float = Field(default=0.0, ge=0.0, le=1.0)
    remote_share: float = Field(default=0.0, ge=0.0, le=1.0)
    salary_disclosure_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    top_skills: list[str] = Field(default_factory=list)
    computed_at: datetime | None = None

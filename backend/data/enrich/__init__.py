"""Deterministic job-posting enrichment package."""

from data.enrich.fields import (
    extract_min_years_experience,
    extract_work_mode_from_text,
    infer_seniority_from_text,
    parse_city_and_country,
    resolve_country_alias,
)
from data.enrich.fx import (
    DEFAULT_FX_RATES_TO_USD,
    FRANKFURTER_LATEST_URL,
    fetch_latest_fx_rates,
    load_or_refresh_fx_rates,
    parse_frankfurter_payload,
)
from data.enrich.pipeline import (
    CURRENT_ENRICHMENT_VERSION,
    ENRICH_JOB_KEY,
    MarketAnalysisScheduler,
    build_analysis_scheduler,
    enrich_posting,
    run_due_enrichment,
    run_enrichment_cycle,
)
from data.enrich.roles import classify_role_family
from data.enrich.salary import (
    annualize_salary,
    default_currency_for_country,
    extract_salary_from_text,
    normalize_salary_to_usd,
)
from data.enrich.skills import (
    SKILL_TAXONOMY,
    SkillCategory,
    SkillSpec,
    canonicalize_skill_token,
    extract_skills,
    get_skill_category,
)

__all__ = [
    "CURRENT_ENRICHMENT_VERSION",
    "DEFAULT_FX_RATES_TO_USD",
    "ENRICH_JOB_KEY",
    "FRANKFURTER_LATEST_URL",
    "SKILL_TAXONOMY",
    "MarketAnalysisScheduler",
    "SkillCategory",
    "SkillSpec",
    "annualize_salary",
    "build_analysis_scheduler",
    "canonicalize_skill_token",
    "classify_role_family",
    "default_currency_for_country",
    "enrich_posting",
    "extract_min_years_experience",
    "extract_salary_from_text",
    "extract_skills",
    "extract_work_mode_from_text",
    "fetch_latest_fx_rates",
    "get_skill_category",
    "infer_seniority_from_text",
    "load_or_refresh_fx_rates",
    "normalize_salary_to_usd",
    "parse_city_and_country",
    "parse_frankfurter_payload",
    "resolve_country_alias",
    "run_due_enrichment",
    "run_enrichment_cycle",
]

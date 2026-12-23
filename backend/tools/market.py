"""Postgres-backed market intelligence LangChain tools for conversational agents.

All tools return plain JSON-serializable dicts shaped for LLM grounding and
OpenUI rendering: successes carry `ok: True` with sample sizes, confidence tags,
USD-standardized compensation, and attribution sources; failures return
`ok: False` with a concise error string instead of raising.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable
from datetime import datetime
from typing import Any, get_args

from langchain_core.tools import BaseTool, tool
from psycopg_pool import AsyncConnectionPool

from data.enrich.fields import resolve_country_alias
from data.enrich.skills import SkillCategory, canonicalize_skill_token
from data.rollups.compute import (
    compute_hiring_outlook,
    confidence_from_sample_size,
    format_attribution_rows,
    format_attribution_source,
)
from db.pool import with_db_retry
from db.rollups import (
    get_rising_skill_stats,
    get_single_skill_stat,
    get_skill_pairs,
    get_skill_top_roles,
    get_snapshot_series,
    get_top_employers,
    get_top_skill_stats,
)
from schemas.analysis import RoleFamily
from schemas.jobs import SeniorityLevel, WorkMode

logger = logging.getLogger(__name__)

VALID_ROLE_FAMILIES: frozenset[str] = frozenset(get_args(RoleFamily))
VALID_WORK_MODES: frozenset[str] = frozenset(get_args(WorkMode))
VALID_SENIORITIES: frozenset[str] = frozenset(get_args(SeniorityLevel))
VALID_SKILL_CATEGORIES: frozenset[str] = frozenset(get_args(SkillCategory))
VALID_SORT_BY: frozenset[str] = frozenset({"recent", "salary_desc"})

_ROLE_FAMILY_ALIASES: dict[str, str] = {
    "swe": "software_engineering",
    "software": "software_engineering",
    "software_engineer": "software_engineering",
    "backend": "backend_engineering",
    "back_end": "backend_engineering",
    "frontend": "frontend_engineering",
    "front_end": "frontend_engineering",
    "fullstack": "fullstack_engineering",
    "full_stack": "fullstack_engineering",
    "mobile": "mobile_engineering",
    "data": "data_engineering",
    "data_science": "data_science_ml",
    "ml": "data_science_ml",
    "machine_learning": "data_science_ml",
    "ai": "ai_engineering",
    "genai": "ai_engineering",
    "analytics": "data_analytics",
    "bi": "data_analytics",
    "devops": "devops_platform",
    "sre": "devops_platform",
    "platform": "devops_platform",
    "security": "security_engineering",
    "infosec": "security_engineering",
    "qa": "qa_testing",
    "testing": "qa_testing",
    "embedded": "embedded_systems",
    "em": "engineering_management",
    "pm": "product_management",
    "product": "product_management",
    "design": "design_ux",
    "ux": "design_ux",
    "ui": "design_ux",
    "sales": "sales_gtm",
    "gtm": "sales_gtm",
    "support": "customer_success",
    "cs": "customer_success",
    "finance": "finance_ops",
    "ops": "finance_ops",
    "hr": "hr_recruiting",
    "recruiting": "hr_recruiting",
}

OVERVIEW_COUNTS_SQL = """
SELECT
    COUNT(*)::INTEGER AS total_postings,
    COUNT(*) FILTER (WHERE is_active)::INTEGER AS active_postings,
    COUNT(*) FILTER (WHERE is_active AND enriched_at IS NOT NULL)::INTEGER AS enriched_active,
    COUNT(*) FILTER (
        WHERE is_active AND salary_annual_usd_mid IS NOT NULL
    )::INTEGER AS salary_disclosed_active
FROM job_postings
"""

OVERVIEW_COUNTRIES_SQL = """
SELECT
    COALESCE(NULLIF(country_code, ''), 'UNKNOWN') AS country_code,
    COUNT(*)::INTEGER AS active_postings
FROM job_postings
WHERE is_active = TRUE
GROUP BY 1
ORDER BY active_postings DESC, country_code ASC
LIMIT 15
"""

OVERVIEW_ROLES_SQL = """
SELECT
    COALESCE(NULLIF(role_family, ''), 'other') AS role_family,
    COUNT(*)::INTEGER AS active_postings,
    COUNT(*) FILTER (WHERE salary_annual_usd_mid IS NOT NULL)::INTEGER AS salary_n,
    PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY salary_annual_usd_mid)
        FILTER (WHERE salary_annual_usd_mid IS NOT NULL) AS salary_usd_median
FROM job_postings
WHERE is_active = TRUE
GROUP BY 1
ORDER BY active_postings DESC, role_family ASC
LIMIT 12
"""

OVERVIEW_SOURCES_SQL = """
SELECT
    source_key,
    source,
    status,
    last_success_at
FROM ingestion_schedule
ORDER BY source_key ASC
"""

OVERVIEW_META_SQL = """
SELECT
    (SELECT last_success_at FROM analysis_schedule WHERE job_key = 'refresh_market_rollups') AS last_rollup_at,
    (SELECT MAX(as_of_date) FROM fx_rates) AS fx_as_of_date,
    (SELECT last_success_at FROM analysis_schedule WHERE job_key = 'enrich_postings') AS last_enrichment_at,
    (
        SELECT source_attributions
        FROM market_snapshots_daily
        WHERE country_code = 'ALL'
          AND role_family = 'ALL'
        ORDER BY snapshot_date DESC
        LIMIT 1
    ) AS cached_attributions
"""

FX_AS_OF_SQL = "SELECT MAX(as_of_date) FROM fx_rates"

OVERVIEW_ATTRIBUTIONS_SQL = """
SELECT DISTINCT
    ref.value->>'source' AS source_name,
    ref.value->>'attribution_url' AS attribution_url
FROM job_postings AS jp,
     LATERAL jsonb_each(jp.source_refs) AS ref(key, value)
WHERE jp.is_active = TRUE
  AND ref.value->>'attribution_url' IS NOT NULL
ORDER BY source_name ASC
LIMIT 20
"""

FTS_EXPR = (
    "to_tsvector('simple', "
    "coalesce(title, '') || ' ' || "
    "coalesce(company_name, '') || ' ' || "
    "coalesce(location, '') || ' ' || "
    "coalesce(description_text, ''))"
)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _normalize_country_filter(country_code: str | None) -> tuple[str | None, str | None]:
    if country_code is None or not country_code.strip():
        return "ALL", None
    cleaned = country_code.strip()
    upper = cleaned.upper()
    if upper in {"ALL", "UNKNOWN"}:
        return upper, None
    aliased = resolve_country_alias(cleaned)
    if aliased is not None:
        return aliased, None
    if len(upper) != 2 or not upper.isalpha():
        return (
            None,
            "country_code must be a 2-letter ISO code (e.g. 'GB', 'US', 'DE'), country name, 'ALL', or 'UNKNOWN'.",
        )
    return upper, None


def _normalize_role_filter(role_family: str | None) -> tuple[str | None, str | None]:
    if role_family is None or not role_family.strip():
        return "ALL", None
    cleaned = role_family.strip().lower().replace("-", "_").replace(" ", "_")
    if cleaned == "all":
        return "ALL", None
    cleaned = _ROLE_FAMILY_ALIASES.get(cleaned, cleaned)
    if cleaned not in VALID_ROLE_FAMILIES:
        allowed = ", ".join(sorted(VALID_ROLE_FAMILIES))
        return None, f"Unknown role_family {role_family!r}. Valid values: {allowed}."
    return cleaned, None


def _escape_like(value: str) -> str:
    """Escape SQL LIKE/ILIKE wildcard characters in user-provided filter text."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_cached_attributions(raw: Any) -> list[dict[str, str]]:
    parsed = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(parsed, list):
        return []
    return [{str(k): str(v) for k, v in item.items()} for item in parsed if isinstance(item, dict)]


MAX_TOOL_DB_CONCURRENCY = 2

# Upper bound on counted matches per job search. Broader result sets report
# this cap with total_matches_capped=True instead of forcing full counting.
TOTAL_MATCHES_CAP = 1000


async def _gather_bounded(
    *awaitables: Awaitable[Any],
    max_concurrency: int = MAX_TOOL_DB_CONCURRENCY,
) -> list[Any]:
    """Run independent DB reads with bounded per-call pool concurrency."""
    sem = asyncio.Semaphore(max_concurrency)

    async def _run(coro: Awaitable[Any]) -> Any:
        async with sem:
            return await coro

    return list(await asyncio.gather(*(_run(coro) for coro in awaitables)))


@with_db_retry(operation="market tool query")
async def _fetch_one(pool: AsyncConnectionPool, sql: str, params: Any = None) -> Any:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(sql, params)
        return await cur.fetchone()


@with_db_retry(operation="market tool query")
async def _fetch_all(pool: AsyncConnectionPool, sql: str, params: Any = None) -> list[Any]:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(sql, params)
        return list(await cur.fetchall())


async def _get_fx_as_of_date(pool: AsyncConnectionPool) -> str | None:
    try:
        row = await _fetch_one(pool, FX_AS_OF_SQL)
    except Exception:
        logger.debug("Could not read fx_rates as_of_date", exc_info=True)
        return None
    if not row or row[0] is None:
        return None
    return _iso(row[0])


def _normalize_optional_enum(
    value: str | None,
    *,
    allowed: frozenset[str],
    field_name: str,
) -> tuple[str | None, str | None]:
    if value is None or not value.strip():
        return None, None
    cleaned = value.strip().lower().replace("-", "_").replace(" ", "_")
    if cleaned not in allowed:
        return None, f"Unknown {field_name} {value!r}. Valid values: {', '.join(sorted(allowed))}."
    return cleaned, None


def _format_compensation_block(
    *,
    p25: float | None,
    median: float | None,
    p75: float | None,
    disclosed_count: int,
    active_postings: int,
    min_salary_sample: int,
    extracted_count: int | None = None,
    fx_as_of_date: str | None = None,
) -> dict[str, Any]:
    rate = round(min(1.0, disclosed_count / active_postings), 4) if active_postings > 0 else 0.0
    block: dict[str, Any] = {
        "currency": "USD",
        "period": "annual",
        "disclosed_count": disclosed_count,
        "disclosure_rate": rate,
        "p25": round(p25, 2) if p25 is not None else None,
        "median": round(median, 2) if median is not None else None,
        "p75": round(p75, 2) if p75 is not None else None,
    }
    if extracted_count is not None:
        clamped_extracted = max(0, min(extracted_count, disclosed_count))
        block["salary_sources"] = {
            "structured": disclosed_count - clamped_extracted,
            "extracted": clamped_extracted,
        }
    if fx_as_of_date is not None:
        block["fx_as_of_date"] = fx_as_of_date
    if disclosed_count < min_salary_sample:
        block["p25"] = None
        block["median"] = None
        block["p75"] = None
        block["note"] = (
            f"Salary percentiles suppressed because only {disclosed_count} postings "
            f"disclosed pay (minimum {min_salary_sample} required for reliable benchmarks)."
        )
    return block


def _extract_attributions_from_refs(source_refs_list: list[Any]) -> list[dict[str, str]]:
    seen: set[str] = set()
    sources: list[dict[str, str]] = []
    for raw in source_refs_list:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(parsed, dict):
            continue
        for ref in parsed.values():
            if not isinstance(ref, dict):
                continue
            url = ref.get("attribution_url") or ref.get("url")
            source_name = ref.get("source") or "Job board"
            if not isinstance(url, str) or not url.strip():
                continue
            clean_url = url.strip()
            if clean_url in seen:
                continue
            seen.add(clean_url)
            sources.append(format_attribution_source(str(source_name), clean_url))
    return sources


def _build_posting_where(
    *,
    country_code: str,
    role_family: str,
    query: str | None = None,
    company_name: str | None = None,
    city: str | None = None,
    work_mode: str | None = None,
    seniority: str | None = None,
    skills: list[str] | None = None,
    salary_only: bool = False,
    active_only: bool = True,
) -> tuple[str, list[Any]]:
    clauses: list[str] = ["is_active = TRUE"] if active_only else []
    params: list[Any] = []

    if country_code == "UNKNOWN":
        clauses.append("(country_code IS NULL OR country_code = '')")
    elif country_code != "ALL":
        clauses.append("country_code = %s")
        params.append(country_code)
    if role_family != "ALL":
        clauses.append("role_family = %s")
        params.append(role_family)
    if company_name and company_name.strip():
        pattern = f"%{_escape_like(company_name.strip())}%"
        clauses.append(r"company_name ILIKE %s ESCAPE '\'")
        params.append(pattern)
    if city and city.strip():
        pattern = f"%{_escape_like(city.strip())}%"
        clauses.append(r"(city ILIKE %s ESCAPE '\' OR location ILIKE %s ESCAPE '\')")
        params.extend([pattern, pattern])
    if work_mode:
        clauses.append("work_mode = %s")
        params.append(work_mode)
    if seniority:
        clauses.append("seniority = %s")
        params.append(seniority)
    if skills:
        clauses.append("skills @> %s::text[]")
        params.append(skills)
    if salary_only:
        clauses.append("salary_annual_usd_mid IS NOT NULL")
    if query and query.strip():
        clauses.append(f"{FTS_EXPR} @@ websearch_to_tsquery('simple', %s)")
        params.append(query.strip())

    return " AND ".join(clauses) if clauses else "TRUE", params


async def _query_live_slice_snapshot(
    pool: AsyncConnectionPool,
    *,
    country_code: str,
    role_family: str,
    query: str | None,
    city: str | None,
    work_mode: str | None,
    seniority: str | None,
    min_salary_sample: int,
    top_employers_limit: int = 5,
) -> dict[str, Any]:
    slice_where_sql, params = _build_posting_where(
        country_code=country_code,
        role_family=role_family,
        query=query,
        city=city,
        work_mode=work_mode,
        seniority=seniority,
        active_only=False,
    )
    active_where_sql = (
        f"is_active = TRUE AND {slice_where_sql}"
        if slice_where_sql != "TRUE"
        else "is_active = TRUE"
    )
    inflow_where_sql = (
        "(is_active = TRUE OR COALESCE(posted_at, first_seen_at) >= NOW() - INTERVAL '30 days')"
    )
    if slice_where_sql != "TRUE":
        inflow_where_sql = f"{inflow_where_sql} AND {slice_where_sql}"

    # Match QUERY_SNAPSHOT_AGGREGATES_SQL: count 7d/30d inflow across both active
    # and recently expired postings while keeping stock metrics on is_active = TRUE.
    agg_sql = f"""
    SELECT
        COUNT(*) FILTER (WHERE is_active)::INTEGER AS active_postings,
        COUNT(*) FILTER (
            WHERE COALESCE(posted_at, first_seen_at) >= NOW() - INTERVAL '7 days'
        )::INTEGER AS new_postings_7d,
        COUNT(*) FILTER (
            WHERE COALESCE(posted_at, first_seen_at) >= NOW() - INTERVAL '30 days'
        )::INTEGER AS new_postings_30d,
        COUNT(DISTINCT company_name) FILTER (WHERE is_active)::INTEGER AS unique_employers,
        COUNT(*) FILTER (WHERE is_active AND work_mode = 'remote')::INTEGER AS remote_count,
        COUNT(*) FILTER (WHERE is_active AND work_mode = 'hybrid')::INTEGER AS hybrid_count,
        COUNT(*) FILTER (WHERE is_active AND work_mode = 'onsite')::INTEGER AS onsite_count,
        COUNT(*) FILTER (WHERE is_active AND work_mode = 'unknown')::INTEGER AS unknown_work_mode_count,
        COUNT(*) FILTER (WHERE is_active AND seniority = 'intern')::INTEGER AS sen_intern,
        COUNT(*) FILTER (WHERE is_active AND seniority = 'entry')::INTEGER AS sen_entry,
        COUNT(*) FILTER (WHERE is_active AND seniority = 'mid')::INTEGER AS sen_mid,
        COUNT(*) FILTER (WHERE is_active AND seniority = 'senior')::INTEGER AS sen_senior,
        COUNT(*) FILTER (WHERE is_active AND seniority = 'lead')::INTEGER AS sen_lead,
        COUNT(*) FILTER (WHERE is_active AND seniority = 'executive')::INTEGER AS sen_executive,
        COUNT(*) FILTER (WHERE is_active AND seniority = 'unknown')::INTEGER AS sen_unknown,
        COUNT(*) FILTER (
            WHERE is_active AND salary_annual_usd_mid IS NOT NULL
        )::INTEGER AS salary_disclosed_count,
        PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY salary_annual_usd_mid)
            FILTER (WHERE is_active AND salary_annual_usd_mid IS NOT NULL) AS salary_usd_p25,
        PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY salary_annual_usd_mid)
            FILTER (WHERE is_active AND salary_annual_usd_mid IS NOT NULL) AS salary_usd_median,
        PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY salary_annual_usd_mid)
            FILTER (WHERE is_active AND salary_annual_usd_mid IS NOT NULL) AS salary_usd_p75,
        PERCENTILE_CONT(0.50) WITHIN GROUP (
            ORDER BY GREATEST(
                EXTRACT(EPOCH FROM (NOW() - COALESCE(posted_at, first_seen_at))) / 86400.0, 0
            )
        ) FILTER (WHERE is_active) AS median_days_open,
        COUNT(*) FILTER (
            WHERE is_active
              AND salary_annual_usd_mid IS NOT NULL
              AND salary_source = 'extracted'
        )::INTEGER AS salary_extracted_count
    FROM job_postings
    WHERE {inflow_where_sql}
    """

    top_skills_sql = f"""
    SELECT s.skill, COUNT(*)::INTEGER AS cnt
    FROM job_postings, LATERAL unnest(skills) AS s(skill)
    WHERE {active_where_sql} AND s.skill <> ''
    GROUP BY s.skill
    ORDER BY cnt DESC, s.skill ASC
    LIMIT 8
    """

    top_employers_sql = f"""
    SELECT
        company_name,
        COUNT(*)::INTEGER AS cnt,
        COUNT(*) FILTER (WHERE salary_annual_usd_mid IS NOT NULL)::INTEGER AS salary_cnt
    FROM job_postings
    WHERE {active_where_sql}
    GROUP BY company_name
    ORDER BY cnt DESC, company_name ASC
    LIMIT %s
    """

    attr_sql = f"""
    SELECT DISTINCT ref.value->>'source', ref.value->>'attribution_url'
    FROM job_postings, LATERAL jsonb_each(source_refs) AS ref(key, value)
    WHERE {active_where_sql} AND ref.value->>'attribution_url' IS NOT NULL
    ORDER BY 1 ASC
    LIMIT 10
    """

    agg = await _fetch_one(pool, agg_sql, params)
    active_postings = int(agg[0] or 0) if agg else 0

    skill_rows: list[Any] = []
    employer_rows: list[Any] = []
    attr_rows: list[Any] = []
    fx_as_of_date: str | None = None
    if active_postings > 0:
        skill_rows, employer_rows, attr_rows, fx_as_of_date = await _gather_bounded(
            _fetch_all(pool, top_skills_sql, params),
            _fetch_all(pool, top_employers_sql, [*params, top_employers_limit]),
            _fetch_all(pool, attr_sql, params),
            _get_fx_as_of_date(pool),
        )

    seniority_counts = (
        {
            k: v
            for k, v in {
                "intern": int(agg[8] or 0),
                "entry": int(agg[9] or 0),
                "mid": int(agg[10] or 0),
                "senior": int(agg[11] or 0),
                "lead": int(agg[12] or 0),
                "executive": int(agg[13] or 0),
                "unknown": int(agg[14] or 0),
            }.items()
            if v > 0
        }
        if agg
        else {}
    )
    unique_employers = int(agg[3] or 0) if agg else 0
    median_days_open = round(float(agg[19]), 2) if agg and agg[19] is not None else None
    salary_extracted_count = int(agg[20] or 0) if agg and len(agg) > 20 else 0
    outlook, reason = compute_hiring_outlook(
        active_postings=active_postings,
        unique_employers=unique_employers,
        seniority_counts=seniority_counts,
        median_days_open=median_days_open,
    )

    response: dict[str, Any] = {
        "ok": True,
        "mode": "live_slice",
        "filters": {
            "country_code": country_code,
            "role_family": role_family,
            "query": query,
            "city": city,
            "work_mode": work_mode,
            "seniority": seniority,
        },
        "sample_size": active_postings,
        "confidence": confidence_from_sample_size(active_postings),
        "active_postings": active_postings,
        "new_postings_7d": int(agg[1] or 0) if agg else 0,
        "new_postings_30d": int(agg[2] or 0) if agg else 0,
        "unique_employers": unique_employers,
        "work_mode_breakdown": {
            "remote": int(agg[4] or 0) if agg else 0,
            "hybrid": int(agg[5] or 0) if agg else 0,
            "onsite": int(agg[6] or 0) if agg else 0,
            "unknown": int(agg[7] or 0) if agg else 0,
        },
        "seniority_breakdown": seniority_counts,
        "compensation_usd": _format_compensation_block(
            p25=float(agg[16]) if agg and agg[16] is not None else None,
            median=float(agg[17]) if agg and agg[17] is not None else None,
            p75=float(agg[18]) if agg and agg[18] is not None else None,
            disclosed_count=int(agg[15] or 0) if agg else 0,
            active_postings=active_postings,
            min_salary_sample=min_salary_sample,
            extracted_count=salary_extracted_count,
            fx_as_of_date=fx_as_of_date,
        ),
        "median_days_open": median_days_open,
        "hiring_outlook": outlook,
        "hiring_outlook_reason": reason,
        "trend_series": [],
        "top_skills": [
            {
                "skill": str(r[0]),
                "posting_count": int(r[1]),
                "share_of_postings": round(int(r[1]) / active_postings, 4),
            }
            for r in skill_rows
        ],
        "top_employers": [
            {
                "company_name": str(r[0]),
                "active_postings": int(r[1]),
                "share_of_slice": round(int(r[1]) / active_postings, 4),
                "salary_disclosure_rate": (
                    round(int(r[2] or 0) / int(r[1]), 4) if len(r) > 2 and int(r[1]) > 0 else 0.0
                ),
            }
            for r in employer_rows
        ],
        "attribution_sources": format_attribution_rows(attr_rows),
    }
    if active_postings < 10:
        response["coverage_note"] = (
            "Thin indexed data for these filters. Consider broadening filters or using "
            "live web search if available."
        )
    return response


def build_market_tools(
    pool: AsyncConnectionPool,
    *,
    min_salary_sample: int = 5,
) -> list[BaseTool]:
    """Create Postgres-backed market intelligence LangChain tools bound to pool."""

    @tool
    async def get_market_overview() -> dict[str, Any]:
        """Return an overview of the indexed job-market database: coverage, freshness, and top slices.

        Call this first when asked about database stats, what regions or roles are
        indexed, or before deciding whether our indexed database covers a user's
        geography vs. falling back to live web search.
        """
        try:
            counts, country_rows, role_rows, source_rows, meta = await _gather_bounded(
                _fetch_one(pool, OVERVIEW_COUNTS_SQL),
                _fetch_all(pool, OVERVIEW_COUNTRIES_SQL),
                _fetch_all(pool, OVERVIEW_ROLES_SQL),
                _fetch_all(pool, OVERVIEW_SOURCES_SQL),
                _fetch_one(pool, OVERVIEW_META_SQL),
            )
            cached_attributions = (
                _parse_cached_attributions(meta[3]) if meta and len(meta) > 3 and meta[3] else []
            )
            if cached_attributions:
                attribution_sources = cached_attributions
            else:
                attr_rows = await _fetch_all(pool, OVERVIEW_ATTRIBUTIONS_SQL)
                attribution_sources = format_attribution_rows(attr_rows)
        except Exception:
            logger.exception("get_market_overview failed")
            return {"ok": False, "error": "Failed to load market overview from database."}

        total_postings = int(counts[0] or 0) if counts else 0
        active_postings = int(counts[1] or 0) if counts else 0
        enriched_active = int(counts[2] or 0) if counts else 0
        salary_disclosed = int(counts[3] or 0) if counts else 0

        return {
            "ok": True,
            "total_postings": total_postings,
            "total_active_postings": active_postings,
            "enriched_share": (
                round(enriched_active / active_postings, 4) if active_postings > 0 else 0.0
            ),
            "overall_salary_disclosure_rate": (
                round(salary_disclosed / active_postings, 4) if active_postings > 0 else 0.0
            ),
            "compensation_standard": "Annual USD (converted via FX rates from native pay)",
            "countries": [
                {"country_code": str(r[0]), "active_postings": int(r[1])} for r in country_rows
            ],
            "top_role_families": [
                {
                    "role_family": str(r[0]),
                    "active_postings": int(r[1]),
                    "salary_usd_median": (
                        round(float(r[3]), 2)
                        if r[3] is not None and int(r[2] or 0) >= min_salary_sample
                        else None
                    ),
                }
                for r in role_rows
            ],
            "sources": [
                {
                    "source_key": str(r[0]),
                    "source": str(r[1]),
                    "status": str(r[2]),
                    "last_success_at": _iso(r[3]),
                }
                for r in source_rows
            ],
            "last_enrichment_at": _iso(meta[2]) if meta and len(meta) > 2 else None,
            "last_rollup_at": _iso(meta[0]) if meta else None,
            "fx_as_of_date": _iso(meta[1]) if meta else None,
            "attribution_sources": attribution_sources,
        }

    @tool
    async def get_market_snapshot(
        role_family: str | None = None,
        country_code: str | None = None,
        query: str | None = None,
        city: str | None = None,
        work_mode: str | None = None,
        seniority: str | None = None,
        top_employers_limit: int = 5,
    ) -> dict[str, Any]:
        """Get demand, hiring outlook, work-mode/seniority mix, USD salary IQR, top skills, and top employers.

        Uses fast precomputed daily rollups (with historical trend series) when
        querying by country_code and/or role_family, and automatically falls back
        to a live filtered database aggregate when custom filters (query, city,
        work_mode, seniority) are supplied.

        Args:
            role_family: Canonical role family or shorthand, e.g. 'backend_engineering'
                (or 'backend'), 'data_engineering', 'ai_engineering', 'product_management'.
                Omit for all roles.
            country_code: 2-letter ISO country code or country name, e.g. 'GB', 'US',
                'DE', 'Germany', or 'UNKNOWN'. Omit for all countries.
            query: Optional free-text keyword filter, e.g. 'Rust' or 'FastAPI'.
            city: Optional city filter, e.g. 'London', 'Berlin'.
            work_mode: Optional work mode ('remote', 'hybrid', 'onsite').
            seniority: Optional seniority ('intern', 'entry', 'mid', 'senior', 'lead', 'executive').
            top_employers_limit: Max top employers to return (1 to 25, default 5).
        """
        cc, cc_err = _normalize_country_filter(country_code)
        if cc_err or cc is None:
            return {"ok": False, "error": cc_err or "Invalid country_code."}

        rf, rf_err = _normalize_role_filter(role_family)
        if rf_err or rf is None:
            return {"ok": False, "error": rf_err or "Invalid role_family."}

        wm, wm_err = _normalize_optional_enum(
            work_mode, allowed=VALID_WORK_MODES, field_name="work_mode"
        )
        if wm_err:
            return {"ok": False, "error": wm_err}

        sen, sen_err = _normalize_optional_enum(
            seniority, allowed=VALID_SENIORITIES, field_name="seniority"
        )
        if sen_err:
            return {"ok": False, "error": sen_err}

        clamped_employers_limit = max(1, min(int(top_employers_limit), 25))
        use_live = any(bool(v and v.strip()) for v in (query, city, wm, sen))

        try:
            if not use_live:
                series = await get_snapshot_series(pool, country_code=cc, role_family=rf, limit=30)
                if series:
                    latest = series[0]
                    top_skills, top_employers, fx_as_of_date = await _gather_bounded(
                        get_top_skill_stats(pool, country_code=cc, role_family=rf, limit=8),
                        get_top_employers(
                            pool,
                            country_code=cc,
                            role_family=rf,
                            limit=clamped_employers_limit,
                        ),
                        _get_fx_as_of_date(pool),
                    )
                    trend_points = [
                        {
                            "date": snap.snapshot_date.isoformat(),
                            "active_postings": snap.active_postings,
                            "new_postings_7d": snap.new_postings_7d,
                            "salary_usd_median": snap.salary_usd_median,
                        }
                        for snap in reversed(series)
                    ]
                    response: dict[str, Any] = {
                        "ok": True,
                        "mode": "rollup",
                        "as_of_date": latest.snapshot_date.isoformat(),
                        "filters": {"country_code": cc, "role_family": rf},
                        "sample_size": latest.active_postings,
                        "confidence": confidence_from_sample_size(latest.active_postings),
                        "active_postings": latest.active_postings,
                        "new_postings_7d": latest.new_postings_7d,
                        "new_postings_30d": latest.new_postings_30d,
                        "expired_postings_7d": latest.expired_postings_7d,
                        "unique_employers": latest.unique_employers,
                        "work_mode_breakdown": {
                            "remote": latest.remote_count,
                            "hybrid": latest.hybrid_count,
                            "onsite": latest.onsite_count,
                            "unknown": latest.unknown_work_mode_count,
                        },
                        "seniority_breakdown": latest.seniority_counts,
                        "compensation_usd": _format_compensation_block(
                            p25=latest.salary_usd_p25,
                            median=latest.salary_usd_median,
                            p75=latest.salary_usd_p75,
                            disclosed_count=latest.salary_disclosed_count,
                            active_postings=latest.active_postings,
                            min_salary_sample=min_salary_sample,
                            extracted_count=latest.salary_extracted_count,
                            fx_as_of_date=fx_as_of_date,
                        ),
                        "median_days_open": latest.median_days_open,
                        "hiring_outlook": latest.hiring_outlook,
                        "hiring_outlook_reason": latest.hiring_outlook_reason,
                        "trend_series": trend_points,
                        "top_skills": [
                            {
                                "skill": s.skill,
                                "category": s.skill_category,
                                "posting_count": s.posting_count,
                                "share_of_postings": s.share_of_postings,
                                "trend_delta_pct": s.trend_delta_pct,
                                "salary_usd_median": (
                                    s.salary_usd_median
                                    if s.salary_sample_size >= min_salary_sample
                                    else None
                                ),
                            }
                            for s in top_skills
                        ],
                        "top_employers": [
                            {
                                "company_name": e.company_name,
                                "active_postings": e.active_postings,
                                "new_postings_30d": e.new_postings_30d,
                                "share_of_slice": e.share_of_slice,
                                "remote_share": e.remote_share,
                                "salary_disclosure_rate": e.salary_disclosure_rate,
                                "top_skills": e.top_skills,
                            }
                            for e in top_employers
                        ],
                        "attribution_sources": latest.source_attributions,
                    }
                    if latest.active_postings < 10:
                        response["coverage_note"] = (
                            "Thin indexed data for this slice. Consider broadening filters or "
                            "using live web search if available."
                        )
                    return response

            return await _query_live_slice_snapshot(
                pool,
                country_code=cc,
                role_family=rf,
                query=query.strip() if query and query.strip() else None,
                city=city.strip() if city and city.strip() else None,
                work_mode=wm,
                seniority=sen,
                min_salary_sample=min_salary_sample,
                top_employers_limit=clamped_employers_limit,
            )
        except Exception:
            logger.exception("get_market_snapshot failed")
            return {"ok": False, "error": "Failed to compute market snapshot from database."}

    @tool
    async def get_skill_insights(
        skill: str | None = None,
        role_family: str | None = None,
        country_code: str | None = None,
        category: str | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        """Analyze skill demand, rising trends, USD salary premiums, and co-occurring tech stacks.

        Pass `skill` (e.g. 'PostgreSQL', 'postgres', 'Kubernetes', 'Python') for
        a deep dive on one skill including salary premium vs. the slice median
        and commonly paired skills. Omit `skill` to get the top and fastest-rising
        skills for a role or country.

        Args:
            skill: Optional skill name or alias (canonicalized automatically).
            role_family: Optional canonical role family or shorthand filter.
            country_code: Optional 2-letter ISO country code, country name, or 'UNKNOWN'.
            category: Optional skill category ('language', 'frontend_mobile',
                'backend_api', 'database', 'cloud_infra', 'devops', 'data_ai',
                'qa_security', 'product_business').
            limit: Max skills to return in leaderboard mode (1 to 30, default 15).
        """
        cc, cc_err = _normalize_country_filter(country_code)
        if cc_err or cc is None:
            return {"ok": False, "error": cc_err or "Invalid country_code."}

        rf, rf_err = _normalize_role_filter(role_family)
        if rf_err or rf is None:
            return {"ok": False, "error": rf_err or "Invalid role_family."}

        cat, cat_err = _normalize_optional_enum(
            category, allowed=VALID_SKILL_CATEGORIES, field_name="category"
        )
        if cat_err:
            return {"ok": False, "error": cat_err}

        clamped_limit = max(1, min(int(limit), 30))

        try:
            if skill and skill.strip():
                canonical = canonicalize_skill_token(skill) or skill.strip()
                stat = await get_single_skill_stat(
                    pool, skill=canonical, country_code=cc, role_family=rf
                )
                if stat is None:
                    return {
                        "ok": True,
                        "mode": "single_skill",
                        "skill": canonical,
                        "filters": {"country_code": cc, "role_family": rf},
                        "found": False,
                        "sample_size": 0,
                        "confidence": "Low",
                        "coverage_note": (
                            f"No precomputed rollup stats found for {canonical!r} in this slice. "
                            "Try search_indexed_jobs with a free-text query or broaden filters."
                        ),
                    }

                pairs, top_roles, baseline_series, fx_as_of_date = await _gather_bounded(
                    get_skill_pairs(
                        pool, skill=canonical, country_code=cc, role_family=rf, limit=10
                    ),
                    get_skill_top_roles(pool, skill=canonical, country_code=cc, limit=8),
                    get_snapshot_series(pool, country_code=cc, role_family=rf, limit=1),
                    _get_fx_as_of_date(pool),
                )
                baseline_snap = baseline_series[0] if baseline_series else None
                baseline_median = (
                    baseline_snap.salary_usd_median
                    if baseline_snap is not None
                    and baseline_snap.salary_disclosed_count >= min_salary_sample
                    else None
                )
                premium: dict[str, Any] | None = None
                if (
                    stat.salary_sample_size >= min_salary_sample
                    and stat.salary_usd_median is not None
                    and baseline_median is not None
                    and baseline_median > 0
                ):
                    diff = round(stat.salary_usd_median - baseline_median, 2)
                    pct = round((diff / baseline_median) * 100.0, 2)
                    premium = {
                        "slice_baseline_usd_median": baseline_median,
                        "delta_usd": diff,
                        "delta_pct": pct,
                    }

                return {
                    "ok": True,
                    "mode": "single_skill",
                    "found": True,
                    "skill": stat.skill,
                    "category": stat.skill_category,
                    "filters": {"country_code": cc, "role_family": rf},
                    "sample_size": stat.posting_count,
                    "confidence": confidence_from_sample_size(stat.posting_count),
                    "posting_count": stat.posting_count,
                    "total_slice_postings": stat.total_slice_postings,
                    "share_of_postings": stat.share_of_postings,
                    "recent_7d_count": stat.recent_7d_count,
                    "prev_7d_count": stat.prev_7d_count,
                    "trend_delta_pct": stat.trend_delta_pct,
                    "remote_share": stat.remote_share,
                    "compensation_usd": _format_compensation_block(
                        p25=stat.salary_usd_p25,
                        median=stat.salary_usd_median,
                        p75=stat.salary_usd_p75,
                        disclosed_count=stat.salary_sample_size,
                        active_postings=stat.posting_count,
                        min_salary_sample=min_salary_sample,
                        fx_as_of_date=fx_as_of_date,
                    ),
                    "salary_premium_vs_slice": premium,
                    "co_occurring_skills": pairs,
                    "top_role_families": top_roles,
                    "attribution_sources": (
                        baseline_snap.source_attributions if baseline_snap is not None else []
                    ),
                }

            stats, rising, snapshot_head = await _gather_bounded(
                get_top_skill_stats(
                    pool,
                    country_code=cc,
                    role_family=rf,
                    category=cat,
                    limit=clamped_limit,
                ),
                get_rising_skill_stats(
                    pool,
                    country_code=cc,
                    role_family=rf,
                    category=cat,
                    limit=5,
                ),
                get_snapshot_series(pool, country_code=cc, role_family=rf, limit=1),
            )
            return {
                "ok": True,
                "mode": "leaderboard",
                "filters": {"country_code": cc, "role_family": rf, "category": cat},
                "skills_returned": len(stats),
                "skills": [
                    {
                        "skill": s.skill,
                        "category": s.skill_category,
                        "posting_count": s.posting_count,
                        "share_of_postings": s.share_of_postings,
                        "trend_delta_pct": s.trend_delta_pct,
                        "remote_share": s.remote_share,
                        "salary_sample_size": s.salary_sample_size,
                        "salary_usd_median": (
                            s.salary_usd_median
                            if s.salary_sample_size >= min_salary_sample
                            else None
                        ),
                    }
                    for s in stats
                ],
                "rising_skills": [
                    {
                        "skill": s.skill,
                        "trend_delta_pct": s.trend_delta_pct,
                        "recent_7d_count": s.recent_7d_count,
                        "posting_count": s.posting_count,
                    }
                    for s in rising
                ],
                "attribution_sources": (
                    snapshot_head[0].source_attributions if snapshot_head else []
                ),
            }
        except Exception:
            logger.exception("get_skill_insights failed")
            return {"ok": False, "error": "Failed to query skill insights from database."}

    @tool
    async def search_indexed_jobs(
        query: str | None = None,
        skills: list[str] | None = None,
        role_family: str | None = None,
        company_name: str | None = None,
        country_code: str | None = None,
        city: str | None = None,
        work_mode: str | None = None,
        seniority: str | None = None,
        salary_only: bool = False,
        sort_by: str = "recent",
        limit: int = 10,
    ) -> dict[str, Any]:
        """Search active indexed job postings for concrete examples, employers, pay bands, and URLs.

        Args:
            query: Optional full-text search query, e.g. 'FastAPI' or 'platform engineer'.
            skills: Optional list of required skills (canonicalized automatically).
            role_family: Optional canonical role family or shorthand filter.
            company_name: Optional employer name filter (case-insensitive substring match).
            country_code: Optional 2-letter ISO country code, country name, or 'UNKNOWN'.
            city: Optional city filter, e.g. 'London'.
            work_mode: Optional work mode ('remote', 'hybrid', 'onsite').
            seniority: Optional seniority ('intern', 'entry', 'mid', 'senior', 'lead', 'executive').
            salary_only: If True, return only postings with USD-normalized salary data.
            sort_by: Ordering ('recent' for newest first, 'salary_desc' for highest USD pay first).
            limit: Max postings to return (1 to 20, default 10).
        """
        cc, cc_err = _normalize_country_filter(country_code)
        if cc_err or cc is None:
            return {"ok": False, "error": cc_err or "Invalid country_code."}

        rf, rf_err = _normalize_role_filter(role_family)
        if rf_err or rf is None:
            return {"ok": False, "error": rf_err or "Invalid role_family."}

        wm, wm_err = _normalize_optional_enum(
            work_mode, allowed=VALID_WORK_MODES, field_name="work_mode"
        )
        if wm_err:
            return {"ok": False, "error": wm_err}

        sen, sen_err = _normalize_optional_enum(
            seniority, allowed=VALID_SENIORITIES, field_name="seniority"
        )
        if sen_err:
            return {"ok": False, "error": sen_err}

        resolved_sort, sort_err = _normalize_optional_enum(
            sort_by or "recent", allowed=VALID_SORT_BY, field_name="sort_by"
        )
        if sort_err or resolved_sort is None:
            return {"ok": False, "error": sort_err or "Invalid sort_by."}

        canonical_skills: list[str] | None = None
        if skills:
            cleaned = [
                canonicalize_skill_token(item) or item.strip()
                for item in skills
                if isinstance(item, str) and item.strip()
            ]
            canonical_skills = list(dict.fromkeys(cleaned)) or None

        clamped_limit = max(1, min(int(limit), 20))
        where_sql, params = _build_posting_where(
            country_code=cc,
            role_family=rf,
            query=query,
            company_name=company_name,
            city=city,
            work_mode=wm,
            seniority=sen,
            skills=canonical_skills,
            salary_only=salary_only,
        )
        order_sql = (
            "salary_annual_usd_mid DESC NULLS LAST, posted_at DESC NULLS LAST, first_seen_at DESC"
            if resolved_sort == "salary_desc"
            else "posted_at DESC NULLS LAST, first_seen_at DESC"
        )

        # The inner cap bounds count/sort work on broad filters: the window
        # count scans at most TOTAL_MATCHES_CAP + 1 rows per search.
        sql = f"""
        SELECT * FROM (
            SELECT
                title,
                company_name,
                location,
                city,
                country_code,
                work_mode,
                seniority,
                role_family,
                skills,
                salary_min,
                salary_max,
                salary_currency,
                salary_period,
                salary_source,
                salary_annual_usd_min,
                salary_annual_usd_max,
                posted_at,
                url,
                source,
                source_refs,
                COUNT(*) OVER()::INTEGER AS total_matches,
                min_years_experience,
                first_seen_at
            FROM job_postings
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT {TOTAL_MATCHES_CAP + 1}
        ) AS capped
        ORDER BY {order_sql}
        LIMIT %s
        """

        try:
            rows = await _fetch_all(pool, sql, [*params, clamped_limit])
        except Exception:
            logger.exception("search_indexed_jobs failed")
            return {"ok": False, "error": "Failed to search indexed job postings."}

        raw_total = int(rows[0][20]) if rows else 0
        matches_capped = raw_total > TOTAL_MATCHES_CAP
        total_matches = TOTAL_MATCHES_CAP if matches_capped else raw_total
        jobs: list[dict[str, Any]] = []
        raw_refs: list[Any] = []
        for row in rows:
            raw_refs.append(row[19])
            jobs.append(
                {
                    "title": str(row[0]),
                    "company_name": str(row[1]),
                    "location": row[2],
                    "city": row[3],
                    "country_code": row[4],
                    "work_mode": row[5],
                    "seniority": row[6],
                    "min_years_experience": (
                        int(row[21]) if len(row) > 21 and row[21] is not None else None
                    ),
                    "role_family": row[7],
                    "skills": list(row[8] or [])[:8],
                    "salary_min": float(row[9]) if row[9] is not None else None,
                    "salary_max": float(row[10]) if row[10] is not None else None,
                    "salary_currency": row[11],
                    "salary_period": row[12],
                    "salary_source": row[13],
                    "salary_annual_usd_min": float(row[14]) if row[14] is not None else None,
                    "salary_annual_usd_max": float(row[15]) if row[15] is not None else None,
                    "posted_at": _iso(row[16]),
                    "url": str(row[17]),
                    "source": str(row[18]),
                }
            )

        return {
            "ok": True,
            "total_matches": total_matches,
            "total_matches_capped": matches_capped,
            "returned_count": len(jobs),
            "filters": {
                "query": query,
                "skills": canonical_skills,
                "role_family": rf,
                "company_name": company_name.strip()
                if company_name and company_name.strip()
                else None,
                "country_code": cc,
                "city": city,
                "work_mode": wm,
                "seniority": sen,
                "salary_only": salary_only,
                "sort_by": resolved_sort,
            },
            "jobs": jobs,
            "attribution_sources": _extract_attributions_from_refs(raw_refs),
        }

    return [
        get_market_overview,
        get_market_snapshot,
        get_skill_insights,
        search_indexed_jobs,
    ]

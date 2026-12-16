"""Pure deterministic calculations for market rollups, trends, and hiring outlook."""

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from data.enrich.skills import get_skill_category
from schemas.rollups import (
    ConfidenceLevel,
    HiringOutlook,
    MarketEmployerStat,
    MarketSkillPair,
    MarketSkillStat,
    MarketSnapshotDaily,
)

HIGH_CONFIDENCE_MIN_POSTINGS = 30
MEDIUM_CONFIDENCE_MIN_POSTINGS = 10
MIN_OUTLOOK_POSTINGS = 5
MIN_TREND_BASELINE = 3


def confidence_from_sample_size(sample_size: int) -> ConfidenceLevel:
    """Map posting sample size to a transparent High / Medium / Low confidence tag."""
    if sample_size >= HIGH_CONFIDENCE_MIN_POSTINGS:
        return "High"
    if sample_size >= MEDIUM_CONFIDENCE_MIN_POSTINGS:
        return "Medium"
    return "Low"


def compute_hiring_outlook(
    *,
    active_postings: int,
    unique_employers: int,
    seniority_counts: Mapping[str, int],
    median_days_open: float | None,
) -> tuple[HiringOutlook, str]:
    """Compute a transparent deterministic hiring outlook and one-line explanation."""
    if active_postings < MIN_OUTLOOK_POSTINGS:
        return (
            "insufficient_data",
            f"Only {active_postings} active postings in this slice; too few to judge competitiveness.",
        )

    known_seniority = sum(
        count for level, count in seniority_counts.items() if level != "unknown" and count > 0
    )
    senior_plus = (
        seniority_counts.get("senior", 0)
        + seniority_counts.get("lead", 0)
        + seniority_counts.get("executive", 0)
    )
    senior_share = (senior_plus / known_seniority) if known_seniority >= 5 else 0.0
    employer_breadth = unique_employers / active_postings if active_postings > 0 else 0.0

    pressure = 0
    if median_days_open is not None:
        if median_days_open >= 14.0:
            pressure += 2
        elif median_days_open >= 8.0:
            pressure += 1

    if known_seniority >= 5 and senior_share >= 0.60:
        pressure += 1

    if unique_employers >= 15 and employer_breadth >= 0.55:
        pressure += 1

    if (
        median_days_open is not None
        and median_days_open <= 3.0
        and (known_seniority < 5 or senior_share < 0.45)
    ):
        pressure -= 1

    if pressure >= 3:
        outlook: HiringOutlook = "hard_to_fill"
    elif pressure >= 1:
        outlook = "competitive"
    else:
        outlook = "favourable"

    details: list[str] = [f"{unique_employers} employers across {active_postings} active roles"]
    if known_seniority >= 5:
        details.append(f"{round(senior_share * 100)}% senior/lead")
    if median_days_open is not None:
        details.append(f"median {median_days_open:.1f} days open")

    return outlook, "; ".join(details) + "."


def _round_optional(value: Any, digits: int = 2) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def format_attribution_source(source_name: str, url: str) -> dict[str, str]:
    """Build an OpenUI-ready source attribution object (`{title, sourceName, url}`)."""
    display = source_name.strip().title() or "Job Board"
    return {
        "title": f"{display} job listings",
        "sourceName": display,
        "url": url.strip(),
    }


def format_attribution_rows(rows: Sequence[tuple[Any, ...]]) -> list[dict[str, str]]:
    """Convert `(source_name, attribution_url)` rows into deduplicated OpenUI source dicts."""
    seen: set[str] = set()
    sources: list[dict[str, str]] = []
    for row in rows:
        if len(row) < 2 or not row[0] or not row[1]:
            continue
        url = str(row[1]).strip()
        if not url or url in seen:
            continue
        seen.add(url)
        sources.append(format_attribution_source(str(row[0]), url))
    return sources


def build_snapshot_records(
    raw_rows: Sequence[tuple[Any, ...]],
    *,
    snapshot_date: date,
    min_salary_sample: int = 5,
    slice_attributions: Mapping[tuple[str, str], Sequence[dict[str, str]]] | None = None,
) -> list[MarketSnapshotDaily]:
    """Transform QUERY_SNAPSHOT_AGGREGATES_SQL rows into validated MarketSnapshotDaily models."""
    snapshots: list[MarketSnapshotDaily] = []
    for row in raw_rows:
        country_code = str(row[0])
        role_family = str(row[1])
        active_postings = int(row[2] or 0)
        new_postings_7d = int(row[3] or 0)
        new_postings_30d = int(row[4] or 0)
        expired_postings_7d = int(row[5] or 0)
        if active_postings == 0 and expired_postings_7d == 0:
            continue

        unique_employers = int(row[6] or 0)
        remote_count = int(row[7] or 0)
        hybrid_count = int(row[8] or 0)
        onsite_count = int(row[9] or 0)
        unknown_work_mode_count = int(row[10] or 0)

        seniority_counts = {
            "intern": int(row[11] or 0),
            "entry": int(row[12] or 0),
            "mid": int(row[13] or 0),
            "senior": int(row[14] or 0),
            "lead": int(row[15] or 0),
            "executive": int(row[16] or 0),
            "unknown": int(row[17] or 0),
        }
        # Keep JSONB lean by dropping zero-count buckets.
        seniority_counts = {k: v for k, v in seniority_counts.items() if v > 0}

        salary_disclosed_count = int(row[18] or 0)
        disclosure_rate = (
            round(min(1.0, salary_disclosed_count / active_postings), 4)
            if active_postings > 0
            else 0.0
        )
        if salary_disclosed_count >= min_salary_sample:
            p25 = _round_optional(row[19])
            median = _round_optional(row[20])
            p75 = _round_optional(row[21])
        else:
            p25 = median = p75 = None

        median_days_open = _round_optional(row[22])
        salary_extracted_count = int(row[23] or 0) if len(row) > 23 else 0
        outlook, reason = compute_hiring_outlook(
            active_postings=active_postings,
            unique_employers=unique_employers,
            seniority_counts=seniority_counts,
            median_days_open=median_days_open,
        )

        snapshots.append(
            MarketSnapshotDaily(
                snapshot_date=snapshot_date,
                country_code=country_code,
                role_family=role_family,
                active_postings=active_postings,
                new_postings_7d=new_postings_7d,
                new_postings_30d=new_postings_30d,
                expired_postings_7d=expired_postings_7d,
                unique_employers=unique_employers,
                remote_count=remote_count,
                hybrid_count=hybrid_count,
                onsite_count=onsite_count,
                unknown_work_mode_count=unknown_work_mode_count,
                seniority_counts=seniority_counts,
                salary_disclosed_count=salary_disclosed_count,
                salary_extracted_count=min(salary_extracted_count, salary_disclosed_count),
                salary_disclosure_rate=disclosure_rate,
                salary_usd_p25=p25,
                salary_usd_median=median,
                salary_usd_p75=p75,
                median_days_open=median_days_open,
                hiring_outlook=outlook,
                hiring_outlook_reason=reason,
                source_attributions=list(
                    slice_attributions.get((country_code, role_family), ())
                    if slice_attributions is not None
                    else ()
                ),
            )
        )
    return snapshots


def build_skill_stat_records(
    raw_rows: Sequence[tuple[Any, ...]],
    *,
    slice_totals: Mapping[tuple[str, str], int],
    min_salary_sample: int = 5,
    min_trend_baseline: int = MIN_TREND_BASELINE,
) -> list[MarketSkillStat]:
    """Transform QUERY_SKILL_AGGREGATES_SQL rows into MarketSkillStat models."""
    stats: list[MarketSkillStat] = []
    for row in raw_rows:
        country_code = str(row[0])
        role_family = str(row[1])
        skill = str(row[2])
        posting_count = int(row[3] or 0)
        if posting_count <= 0:
            continue

        total_slice = max(
            posting_count, int(slice_totals.get((country_code, role_family), posting_count))
        )
        recent_7d = int(row[4] or 0)
        prev_7d = int(row[5] or 0)
        remote_count = int(row[6] or 0)
        salary_sample_size = int(row[7] or 0)

        trend_delta_pct: float | None = None
        if prev_7d >= min_trend_baseline:
            trend_delta_pct = round(((recent_7d - prev_7d) / prev_7d) * 100.0, 2)

        if salary_sample_size >= min_salary_sample:
            p25 = _round_optional(row[8])
            median = _round_optional(row[9])
            p75 = _round_optional(row[10])
        else:
            p25 = median = p75 = None

        stats.append(
            MarketSkillStat(
                country_code=country_code,
                role_family=role_family,
                skill=skill,
                skill_category=get_skill_category(skill),
                posting_count=posting_count,
                total_slice_postings=total_slice,
                share_of_postings=round(min(1.0, posting_count / total_slice), 4),
                recent_7d_count=recent_7d,
                prev_7d_count=prev_7d,
                trend_delta_pct=trend_delta_pct,
                remote_share=round(min(1.0, remote_count / posting_count), 4),
                salary_sample_size=salary_sample_size,
                salary_usd_p25=p25,
                salary_usd_median=median,
                salary_usd_p75=p75,
            )
        )
    return stats


def build_skill_pair_records(
    raw_rows: Sequence[tuple[Any, ...]],
    *,
    skill_counts: Mapping[tuple[str, str, str], int],
) -> list[MarketSkillPair]:
    """Transform QUERY_SKILL_PAIR_AGGREGATES_SQL rows into MarketSkillPair models."""
    pairs: list[MarketSkillPair] = []
    for row in raw_rows:
        country_code = str(row[0])
        role_family = str(row[1])
        skill_a = str(row[2])
        skill_b = str(row[3])
        # Preserve Postgres collation order from `s1.skill < s2.skill` so inserts
        # always satisfy `CHECK (skill_a < skill_b)` under locale collations.
        if not skill_a or not skill_b or skill_a == skill_b:
            continue
        co_count = int(row[4] or 0)
        if co_count <= 0:
            continue

        count_a = max(
            co_count, int(skill_counts.get((country_code, role_family, skill_a), co_count))
        )
        count_b = max(
            co_count, int(skill_counts.get((country_code, role_family, skill_b), co_count))
        )
        union_count = max(co_count, count_a + count_b - co_count)

        pairs.append(
            MarketSkillPair(
                country_code=country_code,
                role_family=role_family,
                skill_a=skill_a,
                skill_b=skill_b,
                co_posting_count=co_count,
                jaccard_similarity=round(min(1.0, co_count / union_count), 4),
                prob_b_given_a=round(min(1.0, co_count / count_a), 4),
                prob_a_given_b=round(min(1.0, co_count / count_b), 4),
            )
        )
    return pairs


def build_employer_stat_records(
    raw_rows: Sequence[tuple[Any, ...]],
    *,
    slice_totals: Mapping[tuple[str, str], int],
) -> list[MarketEmployerStat]:
    """Transform QUERY_EMPLOYER_AGGREGATES_SQL rows into MarketEmployerStat models."""
    stats: list[MarketEmployerStat] = []
    for row in raw_rows:
        country_code = str(row[0])
        role_family = str(row[1])
        company_name = str(row[2])
        active_postings = int(row[3] or 0)
        if active_postings <= 0:
            continue

        new_postings_30d = int(row[4] or 0)
        remote_count = int(row[5] or 0)
        salary_disclosed_count = int(row[6] or 0)
        top_skills = [str(skill) for skill in (row[7] or []) if skill][:5]
        total_slice = max(
            active_postings, int(slice_totals.get((country_code, role_family), active_postings))
        )

        stats.append(
            MarketEmployerStat(
                country_code=country_code,
                role_family=role_family,
                company_name=company_name,
                active_postings=active_postings,
                new_postings_30d=new_postings_30d,
                share_of_slice=round(min(1.0, active_postings / total_slice), 4),
                remote_share=round(min(1.0, remote_count / active_postings), 4),
                salary_disclosure_rate=round(min(1.0, salary_disclosed_count / active_postings), 4),
                top_skills=top_skills,
            )
        )
    return stats

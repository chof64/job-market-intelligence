"""PostgreSQL DDL, lifecycle sweep, rollup refresh, and query helpers for market stats."""

import json
from collections.abc import Sequence
from datetime import date
from typing import Any

from psycopg_pool import AsyncConnectionPool

from db.pool import with_db_retry
from schemas.rollups import (
    MarketEmployerStat,
    MarketSkillPair,
    MarketSkillStat,
    MarketSnapshotDaily,
)

# Separate idempotent DDL statements for PgBouncer transaction-pooling safety.
ROLLUP_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS market_snapshots_daily (
        snapshot_date DATE NOT NULL,
        country_code TEXT NOT NULL,
        role_family TEXT NOT NULL,
        active_postings INTEGER NOT NULL DEFAULT 0,
        new_postings_7d INTEGER NOT NULL DEFAULT 0,
        new_postings_30d INTEGER NOT NULL DEFAULT 0,
        expired_postings_7d INTEGER NOT NULL DEFAULT 0,
        unique_employers INTEGER NOT NULL DEFAULT 0,
        remote_count INTEGER NOT NULL DEFAULT 0,
        hybrid_count INTEGER NOT NULL DEFAULT 0,
        onsite_count INTEGER NOT NULL DEFAULT 0,
        unknown_work_mode_count INTEGER NOT NULL DEFAULT 0,
        seniority_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
        salary_disclosed_count INTEGER NOT NULL DEFAULT 0,
        salary_extracted_count INTEGER NOT NULL DEFAULT 0,
        salary_disclosure_rate NUMERIC(6, 4) NOT NULL DEFAULT 0,
        salary_usd_p25 NUMERIC(12, 2),
        salary_usd_median NUMERIC(12, 2),
        salary_usd_p75 NUMERIC(12, 2),
        median_days_open NUMERIC(8, 2),
        hiring_outlook TEXT NOT NULL DEFAULT 'insufficient_data',
        hiring_outlook_reason TEXT NOT NULL DEFAULT '',
        source_attributions JSONB NOT NULL DEFAULT '[]'::jsonb,
        computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (snapshot_date, country_code, role_family)
    )
    """,
    "ALTER TABLE market_snapshots_daily ADD COLUMN IF NOT EXISTS salary_extracted_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE market_snapshots_daily ADD COLUMN IF NOT EXISTS source_attributions JSONB NOT NULL DEFAULT '[]'::jsonb",
    """
    CREATE INDEX IF NOT EXISTS idx_market_snapshots_slice_date
        ON market_snapshots_daily (country_code, role_family, snapshot_date DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS market_skill_stats (
        country_code TEXT NOT NULL,
        role_family TEXT NOT NULL,
        skill TEXT NOT NULL,
        skill_category TEXT,
        posting_count INTEGER NOT NULL DEFAULT 0,
        total_slice_postings INTEGER NOT NULL DEFAULT 0,
        share_of_postings NUMERIC(6, 4) NOT NULL DEFAULT 0,
        recent_7d_count INTEGER NOT NULL DEFAULT 0,
        prev_7d_count INTEGER NOT NULL DEFAULT 0,
        trend_delta_pct NUMERIC(8, 2),
        remote_share NUMERIC(6, 4) NOT NULL DEFAULT 0,
        salary_sample_size INTEGER NOT NULL DEFAULT 0,
        salary_usd_p25 NUMERIC(12, 2),
        salary_usd_median NUMERIC(12, 2),
        salary_usd_p75 NUMERIC(12, 2),
        computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (country_code, role_family, skill)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_market_skill_stats_slice_count
        ON market_skill_stats (country_code, role_family, posting_count DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_market_skill_stats_skill
        ON market_skill_stats (skill, country_code, role_family)
    """,
    """
    CREATE TABLE IF NOT EXISTS market_skill_pairs (
        country_code TEXT NOT NULL,
        role_family TEXT NOT NULL,
        skill_a TEXT NOT NULL,
        skill_b TEXT NOT NULL,
        co_posting_count INTEGER NOT NULL DEFAULT 0,
        jaccard_similarity NUMERIC(6, 4) NOT NULL DEFAULT 0,
        prob_b_given_a NUMERIC(6, 4) NOT NULL DEFAULT 0,
        prob_a_given_b NUMERIC(6, 4) NOT NULL DEFAULT 0,
        computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (country_code, role_family, skill_a, skill_b),
        CHECK (skill_a < skill_b)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_market_skill_pairs_slice_a
        ON market_skill_pairs (country_code, role_family, skill_a, co_posting_count DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_market_skill_pairs_slice_b
        ON market_skill_pairs (country_code, role_family, skill_b, co_posting_count DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS market_employer_stats (
        country_code TEXT NOT NULL,
        role_family TEXT NOT NULL,
        company_name TEXT NOT NULL,
        active_postings INTEGER NOT NULL DEFAULT 0,
        new_postings_30d INTEGER NOT NULL DEFAULT 0,
        share_of_slice NUMERIC(6, 4) NOT NULL DEFAULT 0,
        remote_share NUMERIC(6, 4) NOT NULL DEFAULT 0,
        salary_disclosure_rate NUMERIC(6, 4) NOT NULL DEFAULT 0,
        top_skills TEXT[] NOT NULL DEFAULT '{}',
        computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (country_code, role_family, company_name)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_market_employer_stats_slice_count
        ON market_employer_stats (country_code, role_family, active_postings DESC)
    """,
)

# Lifecycle sweep: clear expired_at on reactivated rows, then expire postings whose
# last_seen_at lags behind their own source's last_success_at (outage-safe; acts as an
# active-listing TTL for incremental sources that only fetch newer postings).
CLEAR_REACTIVATED_EXPIRY_SQL = """
UPDATE job_postings
SET expired_at = NULL
WHERE is_active = TRUE
  AND expired_at IS NOT NULL
"""

EXPIRE_STALE_POSTINGS_SQL = """
UPDATE job_postings AS jp
SET is_active = FALSE,
    expired_at = COALESCE(jp.expired_at, NOW())
FROM ingestion_schedule AS sched
WHERE jp.source_key = sched.source_key
  AND jp.is_active = TRUE
  AND sched.last_success_at IS NOT NULL
  AND jp.last_seen_at < sched.last_success_at - (%s * INTERVAL '1 day')
"""

# Aggregate snapshot metrics across (country, role), (country), (role), and global ('ALL', 'ALL').
# Inflow counts (new_postings_7d/30d) include postings expired within the window so a 14-day
# active TTL never truncates 30-day hiring velocity.
QUERY_SNAPSHOT_AGGREGATES_SQL = """
WITH base AS (
    SELECT
        COALESCE(NULLIF(country_code, ''), 'UNKNOWN') AS country_bucket,
        COALESCE(NULLIF(role_family, ''), 'other') AS role_bucket,
        is_active,
        company_name,
        work_mode,
        seniority,
        salary_annual_usd_mid,
        salary_source,
        COALESCE(posted_at, first_seen_at) AS effective_posted_at,
        expired_at
    FROM job_postings
    WHERE is_active = TRUE
       OR (expired_at IS NOT NULL AND expired_at >= NOW() - INTERVAL '7 days')
       OR COALESCE(posted_at, first_seen_at) >= NOW() - INTERVAL '30 days'
)
SELECT
    CASE WHEN GROUPING(country_bucket) = 1 THEN 'ALL' ELSE country_bucket END AS country_code,
    CASE WHEN GROUPING(role_bucket) = 1 THEN 'ALL' ELSE role_bucket END AS role_family,
    COUNT(*) FILTER (WHERE is_active)::INTEGER AS active_postings,
    COUNT(*) FILTER (
        WHERE effective_posted_at >= NOW() - INTERVAL '7 days'
    )::INTEGER AS new_postings_7d,
    COUNT(*) FILTER (
        WHERE effective_posted_at >= NOW() - INTERVAL '30 days'
    )::INTEGER AS new_postings_30d,
    COUNT(*) FILTER (
        WHERE NOT is_active AND expired_at >= NOW() - INTERVAL '7 days'
    )::INTEGER AS expired_postings_7d,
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
        ORDER BY GREATEST(EXTRACT(EPOCH FROM (NOW() - effective_posted_at)) / 86400.0, 0)
    ) FILTER (WHERE is_active) AS median_days_open,
    COUNT(*) FILTER (
        WHERE is_active
          AND salary_annual_usd_mid IS NOT NULL
          AND salary_source = 'extracted'
    )::INTEGER AS salary_extracted_count
FROM base
GROUP BY GROUPING SETS (
    (country_bucket, role_bucket),
    (country_bucket),
    (role_bucket),
    ()
)
"""

QUERY_SKILL_AGGREGATES_SQL = """
WITH skill_rows AS (
    SELECT
        COALESCE(NULLIF(jp.country_code, ''), 'UNKNOWN') AS country_bucket,
        COALESCE(NULLIF(jp.role_family, ''), 'other') AS role_bucket,
        s.skill,
        jp.is_active,
        jp.work_mode,
        jp.salary_annual_usd_mid,
        COALESCE(jp.posted_at, jp.first_seen_at) AS effective_posted_at
    FROM job_postings AS jp
    CROSS JOIN LATERAL unnest(jp.skills) AS s(skill)
    WHERE (
        jp.is_active = TRUE
        OR COALESCE(jp.posted_at, jp.first_seen_at) >= NOW() - INTERVAL '14 days'
    )
      AND s.skill <> ''
)
SELECT
    CASE WHEN GROUPING(country_bucket) = 1 THEN 'ALL' ELSE country_bucket END AS country_code,
    CASE WHEN GROUPING(role_bucket) = 1 THEN 'ALL' ELSE role_bucket END AS role_family,
    skill,
    COUNT(*) FILTER (WHERE is_active)::INTEGER AS posting_count,
    COUNT(*) FILTER (
        WHERE effective_posted_at >= NOW() - INTERVAL '7 days'
    )::INTEGER AS recent_7d_count,
    COUNT(*) FILTER (
        WHERE effective_posted_at >= NOW() - INTERVAL '14 days'
          AND effective_posted_at < NOW() - INTERVAL '7 days'
    )::INTEGER AS prev_7d_count,
    COUNT(*) FILTER (WHERE is_active AND work_mode = 'remote')::INTEGER AS remote_count,
    COUNT(*) FILTER (
        WHERE is_active AND salary_annual_usd_mid IS NOT NULL
    )::INTEGER AS salary_sample_size,
    PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY salary_annual_usd_mid)
        FILTER (WHERE is_active AND salary_annual_usd_mid IS NOT NULL) AS salary_usd_p25,
    PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY salary_annual_usd_mid)
        FILTER (WHERE is_active AND salary_annual_usd_mid IS NOT NULL) AS salary_usd_median,
    PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY salary_annual_usd_mid)
        FILTER (WHERE is_active AND salary_annual_usd_mid IS NOT NULL) AS salary_usd_p75
FROM skill_rows
GROUP BY GROUPING SETS (
    (country_bucket, role_bucket, skill),
    (country_bucket, skill),
    (role_bucket, skill),
    (skill)
)
HAVING COUNT(*) FILTER (WHERE is_active) > 0
"""

QUERY_SKILL_PAIR_AGGREGATES_SQL = """
WITH active_pairs AS (
    SELECT
        COALESCE(NULLIF(jp.country_code, ''), 'UNKNOWN') AS country_bucket,
        COALESCE(NULLIF(jp.role_family, ''), 'other') AS role_bucket,
        s1.skill AS skill_a,
        s2.skill AS skill_b
    FROM job_postings AS jp
    CROSS JOIN LATERAL unnest(jp.skills) AS s1(skill)
    CROSS JOIN LATERAL unnest(jp.skills) AS s2(skill)
    WHERE jp.is_active = TRUE
      AND s1.skill < s2.skill
      AND s1.skill <> ''
      AND s2.skill <> ''
),
grouped AS (
    SELECT
        CASE WHEN GROUPING(country_bucket) = 1 THEN 'ALL' ELSE country_bucket END AS country_code,
        CASE WHEN GROUPING(role_bucket) = 1 THEN 'ALL' ELSE role_bucket END AS role_family,
        skill_a,
        skill_b,
        COUNT(*)::INTEGER AS co_posting_count
    FROM active_pairs
    GROUP BY GROUPING SETS (
        (country_bucket, role_bucket, skill_a, skill_b),
        (country_bucket, skill_a, skill_b),
        (role_bucket, skill_a, skill_b),
        (skill_a, skill_b)
    )
    HAVING COUNT(*) >= %s
),
ranked AS (
    SELECT
        country_code,
        role_family,
        skill_a,
        skill_b,
        co_posting_count,
        ROW_NUMBER() OVER (
            PARTITION BY country_code, role_family, skill_a
            ORDER BY co_posting_count DESC, skill_b ASC
        ) AS rn_a,
        ROW_NUMBER() OVER (
            PARTITION BY country_code, role_family, skill_b
            ORDER BY co_posting_count DESC, skill_a ASC
        ) AS rn_b
    FROM grouped
)
SELECT
    country_code,
    role_family,
    skill_a,
    skill_b,
    co_posting_count
FROM ranked
WHERE rn_a <= %s OR rn_b <= %s
"""

QUERY_EMPLOYER_AGGREGATES_SQL = """
WITH base AS (
    SELECT
        COALESCE(NULLIF(country_code, ''), 'UNKNOWN') AS country_bucket,
        COALESCE(NULLIF(role_family, ''), 'other') AS role_bucket,
        is_active,
        company_name,
        work_mode,
        salary_annual_usd_mid,
        COALESCE(posted_at, first_seen_at) AS effective_posted_at,
        skills
    FROM job_postings
    WHERE is_active = TRUE
       OR COALESCE(posted_at, first_seen_at) >= NOW() - INTERVAL '30 days'
),
grouped AS (
    SELECT
        CASE WHEN GROUPING(country_bucket) = 1 THEN 'ALL' ELSE country_bucket END AS country_code,
        CASE WHEN GROUPING(role_bucket) = 1 THEN 'ALL' ELSE role_bucket END AS role_family,
        company_name,
        COUNT(*) FILTER (WHERE is_active)::INTEGER AS active_postings,
        COUNT(*) FILTER (
            WHERE effective_posted_at >= NOW() - INTERVAL '30 days'
        )::INTEGER AS new_postings_30d,
        COUNT(*) FILTER (WHERE is_active AND work_mode = 'remote')::INTEGER AS remote_count,
        COUNT(*) FILTER (
            WHERE is_active AND salary_annual_usd_mid IS NOT NULL
        )::INTEGER AS salary_disclosed_count
    FROM base
    GROUP BY GROUPING SETS (
        (country_bucket, role_bucket, company_name),
        (country_bucket, company_name),
        (role_bucket, company_name),
        (company_name)
    )
    HAVING COUNT(*) FILTER (WHERE is_active) > 0
),
ranked AS (
    SELECT
        *,
        ROW_NUMBER() OVER (
            PARTITION BY country_code, role_family
            ORDER BY active_postings DESC, new_postings_30d DESC, company_name ASC
        ) AS rn
    FROM grouped
),
top_employers AS (
    SELECT
        country_code,
        role_family,
        company_name,
        active_postings,
        new_postings_30d,
        remote_count,
        salary_disclosed_count
    FROM ranked
    WHERE rn <= %s
),
employer_skills AS (
    SELECT
        te.country_code,
        te.role_family,
        te.company_name,
        s.skill,
        COUNT(*)::INTEGER AS skill_cnt,
        ROW_NUMBER() OVER (
            PARTITION BY te.country_code, te.role_family, te.company_name
            ORDER BY COUNT(*) DESC, s.skill ASC
        ) AS skill_rn
    FROM top_employers AS te
    JOIN base AS b
      ON b.is_active = TRUE
     AND b.company_name = te.company_name
     AND (te.country_code = 'ALL' OR b.country_bucket = te.country_code)
     AND (te.role_family = 'ALL' OR b.role_bucket = te.role_family)
    CROSS JOIN LATERAL unnest(b.skills) AS s(skill)
    WHERE s.skill <> ''
    GROUP BY te.country_code, te.role_family, te.company_name, s.skill
)
SELECT
    te.country_code,
    te.role_family,
    te.company_name,
    te.active_postings,
    te.new_postings_30d,
    te.remote_count,
    te.salary_disclosed_count,
    COALESCE(
        ARRAY_AGG(es.skill ORDER BY es.skill_rn) FILTER (WHERE es.skill_rn <= 5),
        '{}'::text[]
    ) AS top_skills
FROM top_employers AS te
LEFT JOIN employer_skills AS es
  ON es.country_code = te.country_code
 AND es.role_family = te.role_family
 AND es.company_name = te.company_name
 AND es.skill_rn <= 5
GROUP BY
    te.country_code,
    te.role_family,
    te.company_name,
    te.active_postings,
    te.new_postings_30d,
    te.remote_count,
    te.salary_disclosed_count
ORDER BY te.country_code, te.role_family, te.active_postings DESC, te.company_name ASC
"""

QUERY_SLICE_ATTRIBUTIONS_SQL = """
WITH active_refs AS (
    SELECT DISTINCT
        COALESCE(NULLIF(jp.country_code, ''), 'UNKNOWN') AS country_bucket,
        COALESCE(NULLIF(jp.role_family, ''), 'other') AS role_bucket,
        ref.value->>'source' AS source_name,
        ref.value->>'attribution_url' AS attribution_url
    FROM job_postings AS jp,
         LATERAL jsonb_each(jp.source_refs) AS ref(key, value)
    WHERE jp.is_active = TRUE
      AND ref.value->>'source' IS NOT NULL
      AND ref.value->>'attribution_url' IS NOT NULL
)
SELECT
    CASE WHEN GROUPING(country_bucket) = 1 THEN 'ALL' ELSE country_bucket END AS country_code,
    CASE WHEN GROUPING(role_bucket) = 1 THEN 'ALL' ELSE role_bucket END AS role_family,
    source_name,
    attribution_url
FROM active_refs
GROUP BY GROUPING SETS (
    (country_bucket, role_bucket, source_name, attribution_url),
    (country_bucket, source_name, attribution_url),
    (role_bucket, source_name, attribution_url),
    (source_name, attribution_url)
)
ORDER BY country_code, role_family, source_name ASC, attribution_url ASC
"""

DELETE_MARKET_SNAPSHOTS_FOR_DATE_SQL = "DELETE FROM market_snapshots_daily WHERE snapshot_date = %s"

UPSERT_MARKET_SNAPSHOT_SQL = """
INSERT INTO market_snapshots_daily (
    snapshot_date,
    country_code,
    role_family,
    active_postings,
    new_postings_7d,
    new_postings_30d,
    expired_postings_7d,
    unique_employers,
    remote_count,
    hybrid_count,
    onsite_count,
    unknown_work_mode_count,
    seniority_counts,
    salary_disclosed_count,
    salary_extracted_count,
    salary_disclosure_rate,
    salary_usd_p25,
    salary_usd_median,
    salary_usd_p75,
    median_days_open,
    hiring_outlook,
    hiring_outlook_reason,
    source_attributions,
    computed_at
) VALUES (
    %(snapshot_date)s,
    %(country_code)s,
    %(role_family)s,
    %(active_postings)s,
    %(new_postings_7d)s,
    %(new_postings_30d)s,
    %(expired_postings_7d)s,
    %(unique_employers)s,
    %(remote_count)s,
    %(hybrid_count)s,
    %(onsite_count)s,
    %(unknown_work_mode_count)s,
    %(seniority_counts)s::jsonb,
    %(salary_disclosed_count)s,
    %(salary_extracted_count)s,
    %(salary_disclosure_rate)s,
    %(salary_usd_p25)s,
    %(salary_usd_median)s,
    %(salary_usd_p75)s,
    %(median_days_open)s,
    %(hiring_outlook)s,
    %(hiring_outlook_reason)s,
    %(source_attributions)s::jsonb,
    NOW()
)
ON CONFLICT (snapshot_date, country_code, role_family) DO UPDATE SET
    active_postings = EXCLUDED.active_postings,
    new_postings_7d = EXCLUDED.new_postings_7d,
    new_postings_30d = EXCLUDED.new_postings_30d,
    expired_postings_7d = EXCLUDED.expired_postings_7d,
    unique_employers = EXCLUDED.unique_employers,
    remote_count = EXCLUDED.remote_count,
    hybrid_count = EXCLUDED.hybrid_count,
    onsite_count = EXCLUDED.onsite_count,
    unknown_work_mode_count = EXCLUDED.unknown_work_mode_count,
    seniority_counts = EXCLUDED.seniority_counts,
    salary_disclosed_count = EXCLUDED.salary_disclosed_count,
    salary_extracted_count = EXCLUDED.salary_extracted_count,
    salary_disclosure_rate = EXCLUDED.salary_disclosure_rate,
    salary_usd_p25 = EXCLUDED.salary_usd_p25,
    salary_usd_median = EXCLUDED.salary_usd_median,
    salary_usd_p75 = EXCLUDED.salary_usd_p75,
    median_days_open = EXCLUDED.median_days_open,
    hiring_outlook = EXCLUDED.hiring_outlook,
    hiring_outlook_reason = EXCLUDED.hiring_outlook_reason,
    source_attributions = EXCLUDED.source_attributions,
    computed_at = NOW()
"""

DELETE_MARKET_SKILL_STATS_SQL = "DELETE FROM market_skill_stats"
INSERT_MARKET_SKILL_STAT_SQL = """
INSERT INTO market_skill_stats (
    country_code,
    role_family,
    skill,
    skill_category,
    posting_count,
    total_slice_postings,
    share_of_postings,
    recent_7d_count,
    prev_7d_count,
    trend_delta_pct,
    remote_share,
    salary_sample_size,
    salary_usd_p25,
    salary_usd_median,
    salary_usd_p75,
    computed_at
) VALUES (
    %(country_code)s,
    %(role_family)s,
    %(skill)s,
    %(skill_category)s,
    %(posting_count)s,
    %(total_slice_postings)s,
    %(share_of_postings)s,
    %(recent_7d_count)s,
    %(prev_7d_count)s,
    %(trend_delta_pct)s,
    %(remote_share)s,
    %(salary_sample_size)s,
    %(salary_usd_p25)s,
    %(salary_usd_median)s,
    %(salary_usd_p75)s,
    NOW()
)
"""

DELETE_MARKET_SKILL_PAIRS_SQL = "DELETE FROM market_skill_pairs"
INSERT_MARKET_SKILL_PAIR_SQL = """
INSERT INTO market_skill_pairs (
    country_code,
    role_family,
    skill_a,
    skill_b,
    co_posting_count,
    jaccard_similarity,
    prob_b_given_a,
    prob_a_given_b,
    computed_at
) VALUES (
    %(country_code)s,
    %(role_family)s,
    %(skill_a)s,
    %(skill_b)s,
    %(co_posting_count)s,
    %(jaccard_similarity)s,
    %(prob_b_given_a)s,
    %(prob_a_given_b)s,
    NOW()
)
"""

DELETE_MARKET_EMPLOYER_STATS_SQL = "DELETE FROM market_employer_stats"
INSERT_MARKET_EMPLOYER_STAT_SQL = """
INSERT INTO market_employer_stats (
    country_code,
    role_family,
    company_name,
    active_postings,
    new_postings_30d,
    share_of_slice,
    remote_share,
    salary_disclosure_rate,
    top_skills,
    computed_at
) VALUES (
    %(country_code)s,
    %(role_family)s,
    %(company_name)s,
    %(active_postings)s,
    %(new_postings_30d)s,
    %(share_of_slice)s,
    %(remote_share)s,
    %(salary_disclosure_rate)s,
    %(top_skills)s,
    NOW()
)
"""

# Read queries consumed by Phase 3 agent tools.
GET_SNAPSHOT_SERIES_SQL = """
SELECT
    snapshot_date,
    country_code,
    role_family,
    active_postings,
    new_postings_7d,
    new_postings_30d,
    expired_postings_7d,
    unique_employers,
    remote_count,
    hybrid_count,
    onsite_count,
    unknown_work_mode_count,
    seniority_counts,
    salary_disclosed_count,
    salary_disclosure_rate,
    salary_usd_p25,
    salary_usd_median,
    salary_usd_p75,
    median_days_open,
    hiring_outlook,
    hiring_outlook_reason,
    source_attributions,
    computed_at,
    salary_extracted_count
FROM market_snapshots_daily
WHERE country_code = %s
  AND role_family = %s
  AND EXISTS (
      SELECT 1
      FROM market_snapshots_daily AS latest
      WHERE latest.country_code = market_snapshots_daily.country_code
        AND latest.role_family = market_snapshots_daily.role_family
        AND latest.snapshot_date = (SELECT MAX(snapshot_date) FROM market_snapshots_daily)
  )
ORDER BY snapshot_date DESC
LIMIT %s
"""

GET_RISING_SKILL_STATS_SQL = """
SELECT
    country_code,
    role_family,
    skill,
    skill_category,
    posting_count,
    total_slice_postings,
    share_of_postings,
    recent_7d_count,
    prev_7d_count,
    trend_delta_pct,
    remote_share,
    salary_sample_size,
    salary_usd_p25,
    salary_usd_median,
    salary_usd_p75,
    computed_at
FROM market_skill_stats
WHERE country_code = %s
  AND role_family = %s
  AND (%s::text IS NULL OR skill_category = %s)
  AND trend_delta_pct IS NOT NULL
  AND trend_delta_pct > 0
ORDER BY trend_delta_pct DESC, posting_count DESC, skill ASC
LIMIT %s
"""

GET_TOP_SKILL_STATS_SQL = """
SELECT
    country_code,
    role_family,
    skill,
    skill_category,
    posting_count,
    total_slice_postings,
    share_of_postings,
    recent_7d_count,
    prev_7d_count,
    trend_delta_pct,
    remote_share,
    salary_sample_size,
    salary_usd_p25,
    salary_usd_median,
    salary_usd_p75,
    computed_at
FROM market_skill_stats
WHERE country_code = %s
  AND role_family = %s
  AND (%s::text IS NULL OR skill_category = %s)
ORDER BY posting_count DESC, skill ASC
LIMIT %s
"""

GET_SINGLE_SKILL_STAT_SQL = """
SELECT
    country_code,
    role_family,
    skill,
    skill_category,
    posting_count,
    total_slice_postings,
    share_of_postings,
    recent_7d_count,
    prev_7d_count,
    trend_delta_pct,
    remote_share,
    salary_sample_size,
    salary_usd_p25,
    salary_usd_median,
    salary_usd_p75,
    computed_at
FROM market_skill_stats
WHERE country_code = %s
  AND role_family = %s
  AND skill = %s
"""

GET_SKILL_ROLES_SQL = """
SELECT
    role_family,
    posting_count,
    share_of_postings,
    salary_usd_median
FROM market_skill_stats
WHERE country_code = %s
  AND skill = %s
  AND role_family <> 'ALL'
ORDER BY posting_count DESC, role_family ASC
LIMIT %s
"""

GET_SKILL_PAIRS_FOR_SKILL_SQL = """
SELECT
    CASE WHEN skill_a = %s THEN skill_b ELSE skill_a END AS paired_skill,
    co_posting_count,
    jaccard_similarity,
    CASE WHEN skill_a = %s THEN prob_b_given_a ELSE prob_a_given_b END AS conditional_prob
FROM market_skill_pairs
WHERE country_code = %s
  AND role_family = %s
  AND (skill_a = %s OR skill_b = %s)
ORDER BY co_posting_count DESC, jaccard_similarity DESC, paired_skill ASC
LIMIT %s
"""

GET_TOP_EMPLOYERS_SQL = """
SELECT
    country_code,
    role_family,
    company_name,
    active_postings,
    new_postings_30d,
    share_of_slice,
    remote_share,
    salary_disclosure_rate,
    top_skills,
    computed_at
FROM market_employer_stats
WHERE country_code = %s
  AND role_family = %s
ORDER BY active_postings DESC, new_postings_30d DESC, company_name ASC
LIMIT %s
"""


def _snapshot_to_params(snap: MarketSnapshotDaily) -> dict[str, Any]:
    return {
        "snapshot_date": snap.snapshot_date,
        "country_code": snap.country_code,
        "role_family": snap.role_family,
        "active_postings": snap.active_postings,
        "new_postings_7d": snap.new_postings_7d,
        "new_postings_30d": snap.new_postings_30d,
        "expired_postings_7d": snap.expired_postings_7d,
        "unique_employers": snap.unique_employers,
        "remote_count": snap.remote_count,
        "hybrid_count": snap.hybrid_count,
        "onsite_count": snap.onsite_count,
        "unknown_work_mode_count": snap.unknown_work_mode_count,
        "seniority_counts": json.dumps(snap.seniority_counts),
        "salary_disclosed_count": snap.salary_disclosed_count,
        "salary_extracted_count": snap.salary_extracted_count,
        "salary_disclosure_rate": snap.salary_disclosure_rate,
        "salary_usd_p25": snap.salary_usd_p25,
        "salary_usd_median": snap.salary_usd_median,
        "salary_usd_p75": snap.salary_usd_p75,
        "median_days_open": snap.median_days_open,
        "hiring_outlook": snap.hiring_outlook,
        "hiring_outlook_reason": snap.hiring_outlook_reason,
        "source_attributions": json.dumps(snap.source_attributions),
    }


def _skill_stat_to_params(stat: MarketSkillStat) -> dict[str, Any]:
    return {
        "country_code": stat.country_code,
        "role_family": stat.role_family,
        "skill": stat.skill,
        "skill_category": stat.skill_category,
        "posting_count": stat.posting_count,
        "total_slice_postings": stat.total_slice_postings,
        "share_of_postings": stat.share_of_postings,
        "recent_7d_count": stat.recent_7d_count,
        "prev_7d_count": stat.prev_7d_count,
        "trend_delta_pct": stat.trend_delta_pct,
        "remote_share": stat.remote_share,
        "salary_sample_size": stat.salary_sample_size,
        "salary_usd_p25": stat.salary_usd_p25,
        "salary_usd_median": stat.salary_usd_median,
        "salary_usd_p75": stat.salary_usd_p75,
    }


def _skill_pair_to_params(pair: MarketSkillPair) -> dict[str, Any]:
    return {
        "country_code": pair.country_code,
        "role_family": pair.role_family,
        "skill_a": pair.skill_a,
        "skill_b": pair.skill_b,
        "co_posting_count": pair.co_posting_count,
        "jaccard_similarity": pair.jaccard_similarity,
        "prob_b_given_a": pair.prob_b_given_a,
        "prob_a_given_b": pair.prob_a_given_b,
    }


def _employer_stat_to_params(stat: MarketEmployerStat) -> dict[str, Any]:
    return {
        "country_code": stat.country_code,
        "role_family": stat.role_family,
        "company_name": stat.company_name,
        "active_postings": stat.active_postings,
        "new_postings_30d": stat.new_postings_30d,
        "share_of_slice": stat.share_of_slice,
        "remote_share": stat.remote_share,
        "salary_disclosure_rate": stat.salary_disclosure_rate,
        "top_skills": stat.top_skills,
    }


def _decode_snapshot_row(row: tuple[Any, ...]) -> MarketSnapshotDaily:
    raw_seniority = row[12]
    if isinstance(raw_seniority, str):
        seniority_counts = json.loads(raw_seniority)
    elif isinstance(raw_seniority, dict):
        seniority_counts = {str(k): int(v) for k, v in raw_seniority.items()}
    else:
        seniority_counts = {}
    raw_attributions = row[21]
    if isinstance(raw_attributions, str):
        parsed_attr = json.loads(raw_attributions)
    elif isinstance(raw_attributions, list):
        parsed_attr = raw_attributions
    else:
        parsed_attr = []
    source_attributions = [
        {str(k): str(v) for k, v in item.items()} for item in parsed_attr if isinstance(item, dict)
    ]
    return MarketSnapshotDaily(
        snapshot_date=row[0] if isinstance(row[0], date) else date.fromisoformat(str(row[0])),
        country_code=row[1],
        role_family=row[2],
        active_postings=int(row[3]),
        new_postings_7d=int(row[4]),
        new_postings_30d=int(row[5]),
        expired_postings_7d=int(row[6]),
        unique_employers=int(row[7]),
        remote_count=int(row[8]),
        hybrid_count=int(row[9]),
        onsite_count=int(row[10]),
        unknown_work_mode_count=int(row[11]),
        seniority_counts=seniority_counts,
        salary_disclosed_count=int(row[13]),
        salary_extracted_count=int(row[23] or 0) if len(row) > 23 else 0,
        salary_disclosure_rate=float(row[14]),
        salary_usd_p25=float(row[15]) if row[15] is not None else None,
        salary_usd_median=float(row[16]) if row[16] is not None else None,
        salary_usd_p75=float(row[17]) if row[17] is not None else None,
        median_days_open=float(row[18]) if row[18] is not None else None,
        hiring_outlook=row[19],
        hiring_outlook_reason=row[20] or "",
        source_attributions=source_attributions,
        computed_at=row[22],
    )


def _decode_skill_stat_row(row: tuple[Any, ...]) -> MarketSkillStat:
    return MarketSkillStat(
        country_code=row[0],
        role_family=row[1],
        skill=row[2],
        skill_category=row[3],
        posting_count=int(row[4]),
        total_slice_postings=int(row[5]),
        share_of_postings=float(row[6]),
        recent_7d_count=int(row[7]),
        prev_7d_count=int(row[8]),
        trend_delta_pct=float(row[9]) if row[9] is not None else None,
        remote_share=float(row[10]),
        salary_sample_size=int(row[11]),
        salary_usd_p25=float(row[12]) if row[12] is not None else None,
        salary_usd_median=float(row[13]) if row[13] is not None else None,
        salary_usd_p75=float(row[14]) if row[14] is not None else None,
        computed_at=row[15],
    )


def _decode_employer_stat_row(row: tuple[Any, ...]) -> MarketEmployerStat:
    return MarketEmployerStat(
        country_code=row[0],
        role_family=row[1],
        company_name=row[2],
        active_postings=int(row[3]),
        new_postings_30d=int(row[4]),
        share_of_slice=float(row[5]),
        remote_share=float(row[6]),
        salary_disclosure_rate=float(row[7]),
        top_skills=list(row[8] or []),
        computed_at=row[9],
    )


async def ensure_rollups_schema(pool: AsyncConnectionPool) -> None:
    """Create precomputed market rollup tables and indexes if absent."""
    async with pool.connection() as conn, conn.transaction():
        for statement in ROLLUP_SCHEMA_STATEMENTS:
            await conn.execute(statement)


async def expire_stale_postings(
    pool: AsyncConnectionPool,
    *,
    stale_days: int = 14,
) -> int:
    """Expire active postings lagging behind their source's last_success_at."""
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(CLEAR_REACTIVATED_EXPIRY_SQL)
        await cur.execute(EXPIRE_STALE_POSTINGS_SQL, (stale_days,))
        rowcount = getattr(cur, "rowcount", 0)
        return max(0, int(rowcount or 0))


async def query_snapshot_aggregates(pool: AsyncConnectionPool) -> list[tuple[Any, ...]]:
    """Run the GROUPING SETS snapshot aggregate query over job_postings."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(QUERY_SNAPSHOT_AGGREGATES_SQL)
        return list(await cur.fetchall())


async def query_skill_aggregates(pool: AsyncConnectionPool) -> list[tuple[Any, ...]]:
    """Run the GROUPING SETS skill demand & salary aggregate query."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(QUERY_SKILL_AGGREGATES_SQL)
        return list(await cur.fetchall())


async def query_skill_pair_aggregates(
    pool: AsyncConnectionPool,
    *,
    min_pair_count: int = 3,
    max_pairs_per_skill: int = 20,
) -> list[tuple[Any, ...]]:
    """Run the GROUPING SETS skill co-occurrence query capped per skill."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            QUERY_SKILL_PAIR_AGGREGATES_SQL,
            (min_pair_count, max_pairs_per_skill, max_pairs_per_skill),
        )
        return list(await cur.fetchall())


async def query_employer_aggregates(
    pool: AsyncConnectionPool,
    *,
    max_per_slice: int = 50,
) -> list[tuple[Any, ...]]:
    """Run the GROUPING SETS top-employers aggregate query."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(QUERY_EMPLOYER_AGGREGATES_SQL, (max_per_slice,))
        return list(await cur.fetchall())


async def query_slice_attributions(pool: AsyncConnectionPool) -> list[tuple[Any, ...]]:
    """Run the GROUPING SETS active source attribution query."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(QUERY_SLICE_ATTRIBUTIONS_SQL)
        return list(await cur.fetchall())


async def persist_market_rollups(
    pool: AsyncConnectionPool,
    *,
    snapshots: Sequence[MarketSnapshotDaily],
    skill_stats: Sequence[MarketSkillStat],
    skill_pairs: Sequence[MarketSkillPair],
    employer_stats: Sequence[MarketEmployerStat],
    snapshot_date: date | None = None,
) -> int:
    """Atomically replace today's snapshots and current skill/employer rollups."""
    target_date = snapshot_date or (snapshots[0].snapshot_date if snapshots else None)
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        if target_date is not None:
            await cur.execute(DELETE_MARKET_SNAPSHOTS_FOR_DATE_SQL, (target_date,))
        if snapshots:
            await cur.executemany(
                UPSERT_MARKET_SNAPSHOT_SQL,
                [_snapshot_to_params(snap) for snap in snapshots],
            )
        await cur.execute(DELETE_MARKET_SKILL_STATS_SQL)
        if skill_stats:
            await cur.executemany(
                INSERT_MARKET_SKILL_STAT_SQL,
                [_skill_stat_to_params(stat) for stat in skill_stats],
            )
        await cur.execute(DELETE_MARKET_SKILL_PAIRS_SQL)
        if skill_pairs:
            await cur.executemany(
                INSERT_MARKET_SKILL_PAIR_SQL,
                [_skill_pair_to_params(pair) for pair in skill_pairs],
            )
        await cur.execute(DELETE_MARKET_EMPLOYER_STATS_SQL)
        if employer_stats:
            await cur.executemany(
                INSERT_MARKET_EMPLOYER_STAT_SQL,
                [_employer_stat_to_params(stat) for stat in employer_stats],
            )
    return len(snapshots) + len(skill_stats) + len(skill_pairs) + len(employer_stats)


@with_db_retry(operation="rollup query")
async def get_snapshot_series(
    pool: AsyncConnectionPool,
    *,
    country_code: str = "ALL",
    role_family: str = "ALL",
    limit: int = 30,
) -> list[MarketSnapshotDaily]:
    """Fetch recent daily market snapshots for a slice, newest first."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(GET_SNAPSHOT_SERIES_SQL, (country_code, role_family, limit))
        rows = await cur.fetchall()
    return [_decode_snapshot_row(row) for row in rows]


@with_db_retry(operation="rollup query")
async def get_top_skill_stats(
    pool: AsyncConnectionPool,
    *,
    country_code: str = "ALL",
    role_family: str = "ALL",
    category: str | None = None,
    limit: int = 15,
) -> list[MarketSkillStat]:
    """Fetch top skills from market_skill_stats for a slice."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            GET_TOP_SKILL_STATS_SQL,
            (country_code, role_family, category, category, limit),
        )
        rows = await cur.fetchall()
    return [_decode_skill_stat_row(row) for row in rows]


@with_db_retry(operation="rollup query")
async def get_rising_skill_stats(
    pool: AsyncConnectionPool,
    *,
    country_code: str = "ALL",
    role_family: str = "ALL",
    category: str | None = None,
    limit: int = 5,
) -> list[MarketSkillStat]:
    """Fetch fastest-rising skills (positive week-over-week delta) in a slice."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            GET_RISING_SKILL_STATS_SQL,
            (country_code, role_family, category, category, limit),
        )
        rows = await cur.fetchall()
    return [_decode_skill_stat_row(row) for row in rows]


@with_db_retry(operation="rollup query")
async def get_single_skill_stat(
    pool: AsyncConnectionPool,
    *,
    skill: str,
    country_code: str = "ALL",
    role_family: str = "ALL",
) -> MarketSkillStat | None:
    """Fetch one skill's precomputed demand and USD pay stats in a slice."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(GET_SINGLE_SKILL_STAT_SQL, (country_code, role_family, skill))
        row = await cur.fetchone()
    if row is None:
        return None
    return _decode_skill_stat_row(row)


@with_db_retry(operation="rollup query")
async def get_skill_top_roles(
    pool: AsyncConnectionPool,
    *,
    skill: str,
    country_code: str = "ALL",
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Fetch top role families requesting a canonical skill."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(GET_SKILL_ROLES_SQL, (country_code, skill, limit))
        rows = await cur.fetchall()
    return [
        {
            "role_family": row[0],
            "posting_count": int(row[1]),
            "share_of_postings": round(float(row[2]), 4),
            "salary_usd_median": float(row[3]) if row[3] is not None else None,
        }
        for row in rows
    ]


@with_db_retry(operation="rollup query")
async def get_skill_pairs(
    pool: AsyncConnectionPool,
    *,
    skill: str,
    country_code: str = "ALL",
    role_family: str = "ALL",
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Fetch top co-occurring skills paired with a canonical skill in a slice."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            GET_SKILL_PAIRS_FOR_SKILL_SQL,
            (skill, skill, country_code, role_family, skill, skill, limit),
        )
        rows = await cur.fetchall()
    return [
        {
            "skill": row[0],
            "co_posting_count": int(row[1]),
            "jaccard_similarity": round(float(row[2]), 4),
            "conditional_probability": round(float(row[3]), 4),
        }
        for row in rows
    ]


@with_db_retry(operation="rollup query")
async def get_top_employers(
    pool: AsyncConnectionPool,
    *,
    country_code: str = "ALL",
    role_family: str = "ALL",
    limit: int = 10,
) -> list[MarketEmployerStat]:
    """Fetch top hiring employers from market_employer_stats for a slice."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(GET_TOP_EMPLOYERS_SQL, (country_code, role_family, limit))
        rows = await cur.fetchall()
    return [_decode_employer_stat_row(row) for row in rows]

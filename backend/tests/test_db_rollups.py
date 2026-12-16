"""Unit tests for db/rollups.py DDL, parameter binding, row decoding, and Postgres round-trip."""

import asyncio
import os
import re
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from data.enrich.pipeline import CURRENT_ENRICHMENT_VERSION, enrich_posting
from data.normalize import compute_posting_fingerprint
from data.rollups.pipeline import run_rollups_cycle
from db.analysis import (
    apply_posting_enrichments,
    ensure_analysis_schema,
    fetch_postings_for_enrichment,
)
from db.jobs import ensure_jobs_schema, upsert_job_postings
from db.pool import create_pool
from db.rollups import (
    CLEAR_REACTIVATED_EXPIRY_SQL,
    DELETE_MARKET_EMPLOYER_STATS_SQL,
    DELETE_MARKET_SKILL_PAIRS_SQL,
    DELETE_MARKET_SKILL_STATS_SQL,
    DELETE_MARKET_SNAPSHOTS_FOR_DATE_SQL,
    EXPIRE_STALE_POSTINGS_SQL,
    GET_SNAPSHOT_SERIES_SQL,
    INSERT_MARKET_EMPLOYER_STAT_SQL,
    INSERT_MARKET_SKILL_PAIR_SQL,
    INSERT_MARKET_SKILL_STAT_SQL,
    QUERY_EMPLOYER_AGGREGATES_SQL,
    QUERY_SKILL_AGGREGATES_SQL,
    QUERY_SKILL_PAIR_AGGREGATES_SQL,
    QUERY_SNAPSHOT_AGGREGATES_SQL,
    ROLLUP_SCHEMA_STATEMENTS,
    UPSERT_MARKET_SNAPSHOT_SQL,
    ensure_rollups_schema,
    expire_stale_postings,
    get_rising_skill_stats,
    get_single_skill_stat,
    get_skill_pairs,
    get_skill_top_roles,
    get_snapshot_series,
    get_top_employers,
    get_top_skill_stats,
    persist_market_rollups,
    query_skill_pair_aggregates,
)
from schemas.jobs import NormalizedJobPosting
from schemas.rollups import (
    MarketEmployerStat,
    MarketSkillPair,
    MarketSkillStat,
    MarketSnapshotDaily,
)
from tools.market import build_market_tools

_NAMED_PARAM_RE = re.compile(r"%\(([a-z0-9_]+)\)s")


class FakeCursor:
    def __init__(
        self,
        *,
        fetchone_results: list[Any] | None = None,
        fetchall_results: list[list[Any]] | None = None,
        rowcount: int = 0,
    ) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.executemany_calls: list[tuple[str, list[Any]]] = []
        self._fetchone_results = list(fetchone_results or [])
        self._fetchall_results = list(fetchall_results or [])
        self.rowcount = rowcount

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))

    async def executemany(self, sql: str, params_seq: Any) -> None:
        self.executemany_calls.append((sql, list(params_seq)))

    async def fetchone(self) -> Any:
        if self._fetchone_results:
            return self._fetchone_results.pop(0)
        return None

    async def fetchall(self) -> list[Any]:
        if self._fetchall_results:
            return self._fetchall_results.pop(0)
        return []


class FakeConnection:
    def __init__(self, cursor: FakeCursor) -> None:
        self.cursor_obj = cursor
        self.transactions = 0

    async def execute(self, sql: str, params: Any = None) -> None:
        await self.cursor_obj.execute(sql, params)

    @asynccontextmanager
    async def transaction(self):  # type: ignore[no-untyped-def]
        self.transactions += 1
        yield

    @asynccontextmanager
    async def cursor(self):  # type: ignore[no-untyped-def]
        yield self.cursor_obj


class FakePool:
    def __init__(
        self,
        *,
        fetchone_results: list[Any] | None = None,
        fetchall_results: list[list[Any]] | None = None,
        rowcount: int = 0,
    ) -> None:
        self.cursor = FakeCursor(
            fetchone_results=fetchone_results,
            fetchall_results=fetchall_results,
            rowcount=rowcount,
        )
        self.conn = FakeConnection(self.cursor)

    @asynccontextmanager
    async def connection(self):  # type: ignore[no-untyped-def]
        yield self.conn


def test_ensure_rollups_schema_runs_all_ddl_in_transaction() -> None:
    pool = FakePool()
    asyncio.run(ensure_rollups_schema(pool))  # type: ignore[arg-type]

    assert pool.conn.transactions == 1
    assert [sql for sql, _ in pool.cursor.executed] == list(ROLLUP_SCHEMA_STATEMENTS)
    # Inflow windows include expired postings within 30d/14d; skill pairs are capped per skill.
    assert "INTERVAL '30 days'" in QUERY_SNAPSHOT_AGGREGATES_SQL
    assert "salary_source = 'extracted'" in QUERY_SNAPSHOT_AGGREGATES_SQL
    assert "INTERVAL '14 days'" in QUERY_SKILL_AGGREGATES_SQL
    assert "HAVING COUNT(*) FILTER (WHERE is_active) > 0" in QUERY_SKILL_AGGREGATES_SQL
    assert "HAVING COUNT(*) FILTER (WHERE is_active) > 0" in QUERY_EMPLOYER_AGGREGATES_SQL
    assert "WHERE rn_a <= %s OR rn_b <= %s" in QUERY_SKILL_PAIR_AGGREGATES_SQL

    pair_pool = FakePool(fetchall_results=[[]])
    asyncio.run(query_skill_pair_aggregates(pair_pool, min_pair_count=4, max_pairs_per_skill=15))  # type: ignore[arg-type]
    assert pair_pool.cursor.executed == [(QUERY_SKILL_PAIR_AGGREGATES_SQL, (4, 15, 15))]


def test_expire_stale_postings_clears_reactivated_then_expires() -> None:
    pool = FakePool(rowcount=7)
    expired = asyncio.run(expire_stale_postings(pool, stale_days=14))  # type: ignore[arg-type]

    assert expired == 7
    assert pool.conn.transactions == 1
    assert pool.cursor.executed == [
        (CLEAR_REACTIVATED_EXPIRY_SQL, None),
        (EXPIRE_STALE_POSTINGS_SQL, (14,)),
    ]


def test_persist_market_rollups_binds_all_named_sql_params() -> None:
    pool = FakePool()
    snap = MarketSnapshotDaily(
        snapshot_date=date(2026, 12, 15),
        country_code="GB",
        role_family="backend_engineering",
        active_postings=40,
        new_postings_7d=12,
        new_postings_30d=35,
        expired_postings_7d=4,
        unique_employers=25,
        remote_count=10,
        hybrid_count=20,
        onsite_count=8,
        unknown_work_mode_count=2,
        seniority_counts={"senior": 22, "mid": 12},
        salary_disclosed_count=18,
        salary_disclosure_rate=0.45,
        salary_usd_p25=95000.0,
        salary_usd_median=115000.0,
        salary_usd_p75=135000.0,
        median_days_open=14.5,
        hiring_outlook="competitive",
        hiring_outlook_reason="25 employers across 40 active roles.",
        source_attributions=[
            {
                "title": "Arbeitnow job listings",
                "sourceName": "Arbeitnow",
                "url": "https://www.arbeitnow.co.uk",
            }
        ],
    )
    skill_stat = MarketSkillStat(
        country_code="GB",
        role_family="backend_engineering",
        skill="Python",
        skill_category="language",
        posting_count=30,
        total_slice_postings=40,
        share_of_postings=0.75,
        recent_7d_count=10,
        prev_7d_count=8,
        trend_delta_pct=25.0,
        remote_share=0.3,
        salary_sample_size=12,
        salary_usd_p25=100000.0,
        salary_usd_median=120000.0,
        salary_usd_p75=140000.0,
    )
    pair = MarketSkillPair(
        country_code="GB",
        role_family="backend_engineering",
        skill_a="Docker",
        skill_b="Python",
        co_posting_count=18,
        jaccard_similarity=0.5,
        prob_b_given_a=0.75,
        prob_a_given_b=0.6,
    )
    employer = MarketEmployerStat(
        country_code="GB",
        role_family="backend_engineering",
        company_name="Acme",
        active_postings=5,
        new_postings_30d=4,
        share_of_slice=0.125,
        remote_share=0.4,
        salary_disclosure_rate=0.8,
        top_skills=["Python", "PostgreSQL"],
    )

    written = asyncio.run(
        persist_market_rollups(
            pool,  # type: ignore[arg-type]
            snapshots=[snap],
            skill_stats=[skill_stat],
            skill_pairs=[pair],
            employer_stats=[employer],
        )
    )
    assert written == 4
    assert pool.conn.transactions == 1
    assert pool.cursor.executed == [
        (DELETE_MARKET_SNAPSHOTS_FOR_DATE_SQL, (date(2026, 12, 15),)),
        (DELETE_MARKET_SKILL_STATS_SQL, None),
        (DELETE_MARKET_SKILL_PAIRS_SQL, None),
        (DELETE_MARKET_EMPLOYER_STATS_SQL, None),
    ]
    assert [sql for sql, _ in pool.cursor.executemany_calls] == [
        UPSERT_MARKET_SNAPSHOT_SQL,
        INSERT_MARKET_SKILL_STAT_SQL,
        INSERT_MARKET_SKILL_PAIR_SQL,
        INSERT_MARKET_EMPLOYER_STAT_SQL,
    ]
    for sql, params_list in pool.cursor.executemany_calls:
        expected_keys = set(_NAMED_PARAM_RE.findall(sql))
        assert set(params_list[0].keys()) == expected_keys


def test_rollup_read_helpers_decode_rows() -> None:
    ts = datetime(2026, 12, 15, 5, 0, tzinfo=UTC)
    snap_row = (
        date(2026, 12, 15),
        "GB",
        "backend_engineering",
        40,
        12,
        35,
        4,
        25,
        10,
        20,
        8,
        2,
        '{"senior": 22}',
        18,
        0.45,
        95000.0,
        115000.0,
        135000.0,
        14.5,
        "competitive",
        "25 employers.",
        '[{"title": "Arbeitnow job listings", "sourceName": "Arbeitnow", "url": "https://www.arbeitnow.co.uk"}]',
        ts,
        11,
    )
    assert "MAX(snapshot_date)" in GET_SNAPSHOT_SERIES_SQL
    snaps = asyncio.run(
        get_snapshot_series(FakePool(fetchall_results=[[snap_row]]), country_code="GB")  # type: ignore[arg-type]
    )
    assert len(snaps) == 1
    assert snaps[0].seniority_counts == {"senior": 22}
    assert snaps[0].salary_usd_median == 115000.0
    assert snaps[0].salary_extracted_count == 11
    assert snaps[0].source_attributions == [
        {
            "title": "Arbeitnow job listings",
            "sourceName": "Arbeitnow",
            "url": "https://www.arbeitnow.co.uk",
        }
    ]

    skill_row = (
        "GB",
        "ALL",
        "Python",
        "language",
        30,
        40,
        0.75,
        10,
        8,
        25.0,
        0.3,
        12,
        100000.0,
        120000.0,
        140000.0,
        ts,
    )
    top_skills = asyncio.run(
        get_top_skill_stats(FakePool(fetchall_results=[[skill_row]]), country_code="GB")  # type: ignore[arg-type]
    )
    assert top_skills[0].skill == "Python"
    assert top_skills[0].trend_delta_pct == 25.0

    rising_skills = asyncio.run(
        get_rising_skill_stats(FakePool(fetchall_results=[[skill_row]]), country_code="GB")  # type: ignore[arg-type]
    )
    assert rising_skills[0].skill == "Python"
    assert rising_skills[0].trend_delta_pct == 25.0

    single = asyncio.run(
        get_single_skill_stat(
            FakePool(fetchone_results=[skill_row]),  # type: ignore[arg-type]
            skill="Python",
            country_code="GB",
        )
    )
    assert single is not None and single.salary_usd_median == 120000.0
    assert (
        asyncio.run(
            get_single_skill_stat(FakePool(fetchone_results=[None]), skill="Rust")  # type: ignore[arg-type]
        )
        is None
    )

    roles = asyncio.run(
        get_skill_top_roles(
            FakePool(fetchall_results=[[("backend_engineering", 20, 0.8, 120000.0)]]),  # type: ignore[arg-type]
            skill="Python",
        )
    )
    assert roles[0]["role_family"] == "backend_engineering"

    pairs = asyncio.run(
        get_skill_pairs(
            FakePool(fetchall_results=[[("PostgreSQL", 15, 0.5, 0.75)]]),  # type: ignore[arg-type]
            skill="Python",
        )
    )
    assert pairs[0]["skill"] == "PostgreSQL"
    assert pairs[0]["conditional_probability"] == 0.75

    emp_row = ("GB", "ALL", "Acme", 5, 4, 0.125, 0.4, 0.8, ["Python", "Docker"], ts)
    employers = asyncio.run(
        get_top_employers(FakePool(fetchall_results=[[emp_row]]), country_code="GB")  # type: ignore[arg-type]
    )
    assert employers[0].company_name == "Acme"
    assert employers[0].top_skills == ["Python", "Docker"]


@pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="needs TEST_DATABASE_URL pointing to Postgres",
)
def test_rollups_sql_integration_round_trip() -> None:
    """Exercise rollups DDL, collation pairs, expiry sweep, and market tools against Postgres."""
    database_url = os.environ["TEST_DATABASE_URL"]
    token = uuid4().hex[:8]
    company = f"RollupCo-{token}"
    source_key = f"test_{token}"
    fps: list[str] = []
    postings: list[NormalizedJobPosting] = []
    for idx in range(5):
        title = f"Senior Backend Engineer {idx}"
        fp = compute_posting_fingerprint(company_name=company, title=title, location="London")
        fps.append(fp)
        postings.append(
            NormalizedJobPosting(
                source="arbeitnow",
                source_key=source_key,
                external_id=f"slug-{token}-{idx}",
                fingerprint=fp,
                title=title,
                company_name=company,
                description_text=(
                    "Build APIs with Python, pytest, FastAPI, PostgreSQL, Docker, AWS, and .NET. "
                    "Salary: £80,000 - £100,000 per annum."
                ),
                url=f"https://www.arbeitnow.co.uk/jobs/{token}/{idx}",
                location="London, United Kingdom",
                country_code="GB",
                posted_at=datetime.now(tz=UTC) - timedelta(days=10),
            )
        )

    stale_fp = compute_posting_fingerprint(
        company_name=company, title="Expired Backend Role", location="London"
    )
    fps.append(stale_fp)
    postings.append(
        NormalizedJobPosting(
            source="arbeitnow",
            source_key=source_key,
            external_id=f"slug-{token}-stale",
            fingerprint=stale_fp,
            title="Expired Backend Role",
            company_name=company,
            description_text="Legacy Python role.",
            url=f"https://www.arbeitnow.co.uk/jobs/{token}/stale",
            location="London, United Kingdom",
            country_code="GB",
            posted_at=datetime.now(tz=UTC) - timedelta(days=30),
        )
    )

    async def run() -> None:
        pool = create_pool(database_url, min_size=1, max_size=2)
        await pool.open()
        try:
            await ensure_jobs_schema(pool)
            await ensure_analysis_schema(pool)
            await ensure_rollups_schema(pool)
            await upsert_job_postings(pool, postings)

            async with pool.connection() as conn, conn.transaction():
                await conn.execute(
                    """
                    INSERT INTO ingestion_schedule (source_key, source, status, last_success_at)
                    VALUES (%s, 'arbeitnow', 'idle', NOW())
                    ON CONFLICT (source_key) DO UPDATE SET last_success_at = NOW()
                    """,
                    (source_key,),
                )
                await conn.execute(
                    "UPDATE job_postings SET last_seen_at = NOW() - INTERVAL '20 days' "
                    "WHERE fingerprint = %s",
                    (stale_fp,),
                )

            pending = await fetch_postings_for_enrichment(
                pool, target_version=CURRENT_ENRICHMENT_VERSION, limit=500
            )
            ours = [p for p in pending if p.company_name == company]
            await apply_posting_enrichments(
                pool, [enrich_posting(p, fx_rates={"USD": 1.0, "GBP": 1.25}) for p in ours]
            )

            result = await run_rollups_cycle(pool, min_salary_sample=5, min_skill_pair_count=3)
            assert result.status == "completed"

            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    "SELECT is_active, expired_at FROM job_postings WHERE fingerprint = %s",
                    (stale_fp,),
                )
                stale_state = await cur.fetchone()
            assert (
                stale_state is not None and stale_state[0] is False and stale_state[1] is not None
            )

            series = await get_snapshot_series(
                pool, country_code="GB", role_family="backend_engineering", limit=5
            )
            assert series and series[0].active_postings >= 5
            assert series[0].salary_usd_median is not None
            assert series[0].median_days_open is not None and series[0].median_days_open >= 9.0

            tools = {t.name: t for t in build_market_tools(pool, min_salary_sample=5)}
            overview = await tools["get_market_overview"].ainvoke({})
            assert overview["ok"] is True
            snapshot = await tools["get_market_snapshot"].ainvoke(
                {"country_code": "GB", "role_family": "backend_engineering"}
            )
            assert snapshot["ok"] is True and snapshot["mode"] == "rollup"
            skill_res = await tools["get_skill_insights"].ainvoke(
                {"skill": "pytest", "country_code": "GB", "role_family": "backend_engineering"}
            )
            assert skill_res["ok"] is True and skill_res["found"] is True
            board_res = await tools["get_skill_insights"].ainvoke(
                {"country_code": "GB", "role_family": "backend_engineering"}
            )
            assert board_res["ok"] is True and board_res["mode"] == "leaderboard"
            search_res = await tools["search_indexed_jobs"].ainvoke(
                {"skills": ["postgres", "pytest"], "country_code": "GB", "limit": 5}
            )
            assert search_res["ok"] is True and search_res["total_matches"] >= 5
        finally:
            async with pool.connection() as conn, conn.transaction():
                for fp in fps:
                    await conn.execute("DELETE FROM job_postings WHERE fingerprint = %s", (fp,))
                await conn.execute(
                    "DELETE FROM ingestion_schedule WHERE source_key = %s", (source_key,)
                )
            await pool.close()

    asyncio.run(run())

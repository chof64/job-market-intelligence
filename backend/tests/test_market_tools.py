"""Unit tests for Phase 3 Postgres-backed market tools and tool-registry wiring."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage
from pytest import MonkeyPatch

import tools.market as market_mod
from api.config import Settings
from api.main import create_app
from db.lifespan import Database
from schemas.rollups import MarketEmployerStat, MarketSkillStat, MarketSnapshotDaily
from tests.conftest import FakeChatModel
from tools import get_general_tools
from tools.market import build_market_tools


class FakeCursor:
    def __init__(
        self,
        *,
        fetchone_results: list[Any] | None = None,
        fetchall_results: list[list[Any]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.executed: list[tuple[str, Any]] = []
        self._fetchone_results = list(fetchone_results or [])
        self._fetchall_results = list(fetchall_results or [])
        self._error = error

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))
        if self._error is not None:
            raise self._error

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

    @asynccontextmanager
    async def cursor(self):  # type: ignore[no-untyped-def]
        yield self.cursor_obj


class FakePool:
    def __init__(
        self,
        *,
        fetchone_results: list[Any] | None = None,
        fetchall_results: list[list[Any]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.cursor = FakeCursor(
            fetchone_results=fetchone_results,
            fetchall_results=fetchall_results,
            error=error,
        )
        self.conn = FakeConnection(self.cursor)

    @asynccontextmanager
    async def connection(self):  # type: ignore[no-untyped-def]
        yield self.conn


def _tool_map(pool: Any, *, min_salary_sample: int = 5) -> dict[str, Any]:
    return {t.name: t for t in build_market_tools(pool, min_salary_sample=min_salary_sample)}


def test_get_general_tools_registers_market_tools_only_when_pool_present() -> None:
    settings = Settings(tinyfish_api_key="")
    no_db = [t.name for t in get_general_tools(settings, pool=None)]
    assert no_db == ["convert_salary_period"]

    with_db = [t.name for t in get_general_tools(settings, pool=FakePool())]  # type: ignore[arg-type]
    assert with_db == [
        "convert_salary_period",
        "get_market_overview",
        "get_market_snapshot",
        "get_skill_insights",
        "search_indexed_jobs",
    ]


def test_get_market_overview_returns_coverage_and_attributions() -> None:
    ts = datetime(2026, 12, 15, 4, 0, tzinfo=UTC)
    pool = FakePool(
        fetchone_results=[
            (500, 400, 380, 120),  # counts
            (ts, date(2026, 12, 14)),  # meta
        ],
        fetchall_results=[
            [("GB", 400)],  # countries
            [("backend_engineering", 120, 40, 112000.0), ("other", 20, 2, 80000.0)],  # roles
            [("arbeitnow_uk", "arbeitnow", "idle", ts)],  # sources
            [("arbeitnow", "https://www.arbeitnow.co.uk")],  # attributions
        ],
    )
    tool = _tool_map(pool)["get_market_overview"]
    result = asyncio.run(tool.ainvoke({}))

    assert result["ok"] is True
    assert result["total_postings"] == 500
    assert result["total_active_postings"] == 400
    assert result["enriched_share"] == 0.95
    assert result["overall_salary_disclosure_rate"] == 0.3
    assert result["countries"] == [{"country_code": "GB", "active_postings": 400}]
    # 'backend_engineering' has n=40 >= 5 => median kept; 'other' has n=2 < 5 => suppressed.
    assert result["top_role_families"][0]["salary_usd_median"] == 112000.0
    assert result["top_role_families"][1]["salary_usd_median"] is None
    assert result["last_enrichment_at"] is None
    assert result["attribution_sources"] == [
        {
            "title": "Arbeitnow job listings",
            "sourceName": "Arbeitnow",
            "url": "https://www.arbeitnow.co.uk",
        }
    ]

    # When OVERVIEW_META_SQL returns cached rollup attributions, avoid scanning job_postings.
    cached_attr = [
        {
            "title": "Arbeitnow job listings",
            "sourceName": "Arbeitnow",
            "url": "https://www.arbeitnow.co.uk",
        }
    ]
    cached_pool = FakePool(
        fetchone_results=[
            (500, 400, 380, 120),
            (ts, date(2026, 12, 14), ts, cached_attr),
        ],
        fetchall_results=[
            [("GB", 400), ("UNKNOWN", 10)],
            [("backend_engineering", 120, 40, 112000.0)],
            [("arbeitnow_uk", "arbeitnow", "idle", ts)],
        ],
    )
    cached_res = asyncio.run(_tool_map(cached_pool)["get_market_overview"].ainvoke({}))
    assert cached_res["ok"] is True
    assert cached_res["last_enrichment_at"] == ts.isoformat()
    assert cached_res["attribution_sources"] == cached_attr
    assert all("jsonb_each" not in sql for sql, _ in cached_pool.cursor.executed)


def test_get_market_snapshot_rollup_path_and_validation(monkeypatch: MonkeyPatch) -> None:
    pool = FakePool(fetchone_results=[(date(2026, 12, 14),)])
    attributions = [
        {
            "title": "Arbeitnow job listings",
            "sourceName": "Arbeitnow",
            "url": "https://www.arbeitnow.co.uk",
        }
    ]
    snap_new = MarketSnapshotDaily(
        snapshot_date=date(2026, 12, 15),
        country_code="GB",
        role_family="backend_engineering",
        active_postings=45,
        new_postings_7d=12,
        new_postings_30d=40,
        expired_postings_7d=3,
        unique_employers=28,
        remote_count=15,
        hybrid_count=20,
        onsite_count=10,
        seniority_counts={"senior": 25, "mid": 15},
        salary_disclosed_count=18,
        salary_extracted_count=12,
        salary_disclosure_rate=0.4,
        salary_usd_p25=95000.0,
        salary_usd_median=115000.0,
        salary_usd_p75=135000.0,
        median_days_open=14.0,
        hiring_outlook="competitive",
        hiring_outlook_reason="28 employers across 45 active roles.",
        source_attributions=attributions,
    )
    snap_old = snap_new.model_copy(
        update={"snapshot_date": date(2026, 12, 14), "active_postings": 40}
    )

    employer_limits_seen: list[int] = []

    async def fake_series(*args: Any, **kwargs: Any) -> list[MarketSnapshotDaily]:
        _ = (args, kwargs)
        return [snap_new, snap_old]

    async def fake_skills(*args: Any, **kwargs: Any) -> list[MarketSkillStat]:
        _ = (args, kwargs)
        return [
            MarketSkillStat(
                country_code="GB",
                role_family="backend_engineering",
                skill="Python",
                skill_category="language",
                posting_count=36,
                total_slice_postings=45,
                share_of_postings=0.8,
                trend_delta_pct=20.0,
                salary_sample_size=12,
                salary_usd_median=120000.0,
            )
        ]

    async def fake_employers(
        *args: Any, limit: int = 10, **kwargs: Any
    ) -> list[MarketEmployerStat]:
        _ = (args, kwargs)
        employer_limits_seen.append(limit)
        return [
            MarketEmployerStat(
                country_code="GB",
                role_family="backend_engineering",
                company_name="Acme",
                active_postings=5,
                new_postings_30d=4,
                share_of_slice=0.1111,
                remote_share=0.4,
                salary_disclosure_rate=0.8,
                top_skills=["Python", "PostgreSQL"],
            )
        ]

    monkeypatch.setattr(market_mod, "get_snapshot_series", fake_series)
    monkeypatch.setattr(market_mod, "get_top_skill_stats", fake_skills)
    monkeypatch.setattr(market_mod, "get_top_employers", fake_employers)

    tool = _tool_map(pool)["get_market_snapshot"]
    res = asyncio.run(
        tool.ainvoke(
            {
                "country_code": "United Kingdom",
                "role_family": "backend",
                "top_employers_limit": 12,
            }
        )
    )
    assert res["ok"] is True
    assert res["mode"] == "rollup"
    assert res["filters"] == {"country_code": "GB", "role_family": "backend_engineering"}
    assert res["confidence"] == "High"
    assert res["compensation_usd"]["median"] == 115000.0
    assert res["compensation_usd"]["salary_sources"] == {"structured": 6, "extracted": 12}
    assert res["compensation_usd"]["fx_as_of_date"] == "2026-12-14"
    assert [pt["date"] for pt in res["trend_series"]] == ["2026-12-14", "2026-12-15"]
    assert res["top_skills"][0]["skill"] == "Python"
    assert res["top_employers"][0]["company_name"] == "Acme"
    assert res["top_employers"][0]["salary_disclosure_rate"] == 0.8
    assert employer_limits_seen == [12]
    assert res["attribution_sources"] == attributions
    # Rollup path must not fall back to scanning job_postings for attributions.
    assert all("job_postings" not in sql for sql, _ in pool.cursor.executed)

    # UNKNOWN country bucket (returned by get_market_overview) must be accepted.
    unknown_res = asyncio.run(tool.ainvoke({"country_code": "UNKNOWN"}))
    assert unknown_res["ok"] is True
    assert unknown_res["filters"]["country_code"] == "UNKNOWN"

    bad_role = asyncio.run(tool.ainvoke({"role_family": "astronaut"}))
    assert bad_role["ok"] is False
    assert "Unknown role_family" in bad_role["error"]

    bad_cc = asyncio.run(tool.ainvoke({"country_code": "EUROPE"}))
    assert bad_cc["ok"] is False


def test_get_market_snapshot_live_slice_fallback_for_custom_filters() -> None:
    agg_row = (
        6,
        2,
        5,
        5,
        3,
        2,
        1,
        0,
        0,
        1,
        2,
        3,
        0,
        0,
        0,
        2,
        110000.0,
        125000.0,
        140000.0,
        9.0,
    )
    pool = FakePool(
        fetchone_results=[agg_row],
        fetchall_results=[
            [("Rust", 6), ("PostgreSQL", 4)],
            [("Acme", 2)],
            [("arbeitnow", "https://www.arbeitnow.co.uk")],
        ],
    )
    tool = _tool_map(pool, min_salary_sample=5)["get_market_snapshot"]
    res = asyncio.run(tool.ainvoke({"country_code": "GB", "query": "Rust", "city": "London"}))
    assert res["ok"] is True
    assert res["mode"] == "live_slice"
    assert res["sample_size"] == 6
    assert res["confidence"] == "Low"
    # Only 2 disclosed salaries < min_salary_sample=5 => percentiles suppressed with note.
    assert res["compensation_usd"]["median"] is None
    assert "suppressed" in res["compensation_usd"]["note"]
    assert "coverage_note" in res
    # Live slice matches rollup inflow semantics (30d window includes expired rows).
    agg_sql = pool.cursor.executed[0][0]
    assert "INTERVAL '30 days'" in agg_sql
    assert "COUNT(*) FILTER (WHERE is_active)::INTEGER AS active_postings" in agg_sql


def test_gather_bounded_limits_concurrent_db_checkouts() -> None:
    active = 0
    peak = 0

    async def probe(value: int) -> int:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return value * 2

    results = asyncio.run(
        market_mod._gather_bounded(probe(1), probe(2), probe(3), probe(4), probe(5))
    )
    assert results == [2, 4, 6, 8, 10]
    assert peak == market_mod.MAX_TOOL_DB_CONCURRENCY


def test_get_skill_insights_single_skill_canonicalization_and_leaderboard(
    monkeypatch: MonkeyPatch,
) -> None:
    async def fake_single(*args: Any, skill: str, **kwargs: Any) -> MarketSkillStat:
        _ = (args, kwargs)
        assert skill == "PostgreSQL"
        return MarketSkillStat(
            country_code="GB",
            role_family="backend_engineering",
            skill="PostgreSQL",
            skill_category="database",
            posting_count=32,
            total_slice_postings=40,
            share_of_postings=0.8,
            recent_7d_count=10,
            prev_7d_count=5,
            trend_delta_pct=100.0,
            remote_share=0.5,
            salary_sample_size=10,
            salary_usd_p25=110000.0,
            salary_usd_median=130000.0,
            salary_usd_p75=150000.0,
        )

    async def fake_pairs(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        _ = (args, kwargs)
        return [
            {
                "skill": "Python",
                "co_posting_count": 25,
                "jaccard_similarity": 0.7,
                "conditional_probability": 0.78,
            }
        ]

    async def fake_roles(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        _ = (args, kwargs)
        return [
            {
                "role_family": "backend_engineering",
                "posting_count": 32,
                "share_of_postings": 0.8,
                "salary_usd_median": 130000.0,
            }
        ]

    attributions = [
        {
            "title": "Arbeitnow job listings",
            "sourceName": "Arbeitnow",
            "url": "https://www.arbeitnow.co.uk",
        }
    ]

    async def fake_series(*args: Any, **kwargs: Any) -> list[MarketSnapshotDaily]:
        _ = (args, kwargs)
        return [
            MarketSnapshotDaily(
                snapshot_date=date(2026, 12, 15),
                country_code="GB",
                role_family="backend_engineering",
                active_postings=40,
                salary_disclosed_count=18,
                salary_usd_median=100000.0,
                source_attributions=attributions,
            )
        ]

    async def fake_top(*args: Any, **kwargs: Any) -> list[MarketSkillStat]:
        _ = (args, kwargs)
        return [
            MarketSkillStat(
                country_code="ALL",
                role_family="ALL",
                skill="Python",
                skill_category="language",
                posting_count=50,
                total_slice_postings=100,
                share_of_postings=0.5,
                recent_7d_count=15,
                prev_7d_count=10,
                trend_delta_pct=50.0,
            ),
            MarketSkillStat(
                country_code="ALL",
                role_family="ALL",
                skill="Docker",
                skill_category="cloud_infra",
                posting_count=40,
                total_slice_postings=100,
                share_of_postings=0.4,
                recent_7d_count=5,
                prev_7d_count=10,
                trend_delta_pct=-50.0,
            ),
        ]

    async def fake_rising(*args: Any, **kwargs: Any) -> list[MarketSkillStat]:
        _ = (args, kwargs)
        # Rising skill outside top-volume list must still surface in rising_skills.
        return [
            MarketSkillStat(
                country_code="ALL",
                role_family="ALL",
                skill="LangGraph",
                skill_category="data_ai",
                posting_count=12,
                total_slice_postings=100,
                share_of_postings=0.12,
                recent_7d_count=9,
                prev_7d_count=3,
                trend_delta_pct=200.0,
            ),
        ]

    monkeypatch.setattr(market_mod, "get_single_skill_stat", fake_single)
    monkeypatch.setattr(market_mod, "get_skill_pairs", fake_pairs)
    monkeypatch.setattr(market_mod, "get_skill_top_roles", fake_roles)
    monkeypatch.setattr(market_mod, "get_snapshot_series", fake_series)
    monkeypatch.setattr(market_mod, "get_top_skill_stats", fake_top)
    monkeypatch.setattr(market_mod, "get_rising_skill_stats", fake_rising)

    tool = _tool_map(FakePool())["get_skill_insights"]

    # Alias "postgres" resolves automatically to "PostgreSQL" and computes +30% premium.
    deep = asyncio.run(
        tool.ainvoke(
            {"skill": "postgres", "country_code": "GB", "role_family": "backend_engineering"}
        )
    )
    assert deep["ok"] is True
    assert deep["skill"] == "PostgreSQL"
    assert deep["salary_premium_vs_slice"]["delta_usd"] == 30000.0
    assert deep["salary_premium_vs_slice"]["delta_pct"] == 30.0
    assert deep["co_occurring_skills"][0]["skill"] == "Python"
    assert deep["attribution_sources"] == attributions

    board = asyncio.run(tool.ainvoke({"limit": 10}))
    assert board["ok"] is True
    assert board["mode"] == "leaderboard"
    assert [s["skill"] for s in board["rising_skills"]] == ["LangGraph"]
    assert board["attribution_sources"] == attributions

    # When min_salary_sample exceeds disclosed counts, salary_premium_vs_slice must be suppressed.
    strict_tool = _tool_map(FakePool(), min_salary_sample=25)["get_skill_insights"]
    strict_deep = asyncio.run(
        strict_tool.ainvoke(
            {"skill": "postgres", "country_code": "GB", "role_family": "backend_engineering"}
        )
    )
    assert strict_deep["compensation_usd"]["median"] is None
    assert strict_deep["salary_premium_vs_slice"] is None


def test_search_indexed_jobs_canonicalizes_skills_and_handles_db_errors() -> None:
    ts = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
    row = (
        "Senior Backend Engineer",
        "Acme",
        "London, UK",
        "London",
        "GB",
        "hybrid",
        "senior",
        "backend_engineering",
        ["Python", "PostgreSQL", "Kubernetes"],
        80000.0,
        100000.0,
        "GBP",
        "annual",
        "extracted",
        101600.0,
        127000.0,
        ts,
        "https://www.arbeitnow.co.uk/jobs/acme/backend",
        "arbeitnow",
        {"arbeitnow_uk": {"source": "arbeitnow", "attribution_url": "https://www.arbeitnow.co.uk"}},
        14,
        5,
    )
    pool = FakePool(fetchall_results=[[row]])
    tool = _tool_map(pool)["search_indexed_jobs"]

    res = asyncio.run(
        tool.ainvoke(
            {
                "skills": ["postgres", "k8s"],
                "company_name": "Acme_Corp%",
                "country_code": "Germany",
                "role_family": "devops",
                "salary_only": True,
                "sort_by": "salary_desc",
            }
        )
    )
    assert res["ok"] is True
    assert res["total_matches"] == 14
    assert res["returned_count"] == 1
    assert res["filters"]["skills"] == ["PostgreSQL", "Kubernetes"]
    assert res["filters"]["country_code"] == "DE"
    assert res["filters"]["role_family"] == "devops_platform"
    assert res["filters"]["company_name"] == "Acme_Corp%"
    assert res["filters"]["sort_by"] == "salary_desc"
    assert res["jobs"][0]["salary_annual_usd_min"] == 101600.0
    assert res["jobs"][0]["min_years_experience"] == 5
    executed_sql, executed_params = pool.cursor.executed[-1]
    assert "ORDER BY salary_annual_usd_mid DESC NULLS LAST" in executed_sql
    assert "%Acme\\_Corp\\%%" in executed_params
    assert res["attribution_sources"] == [
        {
            "title": "Arbeitnow job listings",
            "sourceName": "Arbeitnow",
            "url": "https://www.arbeitnow.co.uk",
        }
    ]

    # UNKNOWN country translates to NULL/empty country_code check in live SQL.
    unknown_pool = FakePool(fetchall_results=[[]])
    unknown_res = asyncio.run(
        _tool_map(unknown_pool)["search_indexed_jobs"].ainvoke({"country_code": "UNKNOWN"})
    )
    assert unknown_res["ok"] is True
    assert "(country_code IS NULL OR country_code = '')" in unknown_pool.cursor.executed[-1][0]

    # Database failure returns ok=False instead of crashing the turn.
    broken_tool = _tool_map(FakePool(error=RuntimeError("connection lost")))["search_indexed_jobs"]
    err = asyncio.run(broken_tool.ainvoke({"query": "Python"}))
    assert err["ok"] is False
    assert "Failed to search" in err["error"]


def test_search_indexed_jobs_caps_total_matches() -> None:
    ts = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
    base_row = (
        "Engineer",
        "Acme",
        "London, UK",
        "London",
        "GB",
        "remote",
        "mid",
        "backend_engineering",
        ["Python"],
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        ts,
        "https://www.arbeitnow.co.uk/jobs/acme/1",
        "arbeitnow",
        {},
    )
    capped_pool = FakePool(fetchall_results=[[(*base_row, 1001, None)]])
    capped = asyncio.run(
        _tool_map(capped_pool)["search_indexed_jobs"].ainvoke({"query": "engineer"})
    )

    assert capped["ok"] is True
    assert capped["total_matches"] == 1000
    assert capped["total_matches_capped"] is True
    executed_sql = capped_pool.cursor.executed[-1][0]
    assert "LIMIT 1001" in executed_sql
    assert ") AS capped" in executed_sql

    uncapped_pool = FakePool(fetchall_results=[[(*base_row, 14, None)]])
    uncapped = asyncio.run(
        _tool_map(uncapped_pool)["search_indexed_jobs"].ainvoke({"query": "engineer"})
    )
    assert uncapped["total_matches"] == 14
    assert uncapped["total_matches_capped"] is False


def test_chat_route_binds_market_tools_when_db_pool_is_attached(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-test-key")
    monkeypatch.delenv("TINYFISH_API_KEY", raising=False)
    app = create_app()
    fake_pool = FakePool()
    app.state.db = Database(pool=fake_pool, checkpointer=app.state.checkpointer)  # type: ignore[arg-type]

    bound_names: list[str] = []

    class InspectableFakeModel(FakeChatModel):
        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            bound_names.extend(t.name for t in tools)
            return super().bind_tools(tools, **kwargs)

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="Market tools bound.")

    app.state.llm_factory = lambda _settings: InspectableFakeModel(responder=responder)
    client = TestClient(app)

    resp = client.post("/chat", json={"message": "What jobs are indexed?"})
    assert resp.status_code == 200
    assert "get_market_overview" in bound_names
    assert "get_market_snapshot" in bound_names
    assert "get_skill_insights" in bound_names
    assert "search_indexed_jobs" in bound_names

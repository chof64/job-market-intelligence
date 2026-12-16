"""Unit tests for deterministic skills, role, field, salary, and FX extractors."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx2
import pytest
from pytest import MonkeyPatch

import data.enrich.fx as fx_mod
from data.enrich.fields import (
    extract_min_years_experience,
    extract_work_mode_from_text,
    infer_seniority_from_text,
    parse_city_and_country,
)
from data.enrich.fx import (
    DEFAULT_FX_RATES_TO_USD,
    fetch_latest_fx_rates,
    load_or_refresh_fx_rates,
    parse_frankfurter_payload,
)
from data.enrich.roles import classify_role_family
from data.enrich.salary import (
    annualize_salary,
    extract_salary_from_text,
    normalize_salary_to_usd,
)
from data.enrich.skills import (
    canonicalize_skill_token,
    extract_skills,
    get_skill_category,
)
from data.http import JobBoardHttpClient
from schemas.analysis import FxRate


def test_extract_skills_merges_aliases_and_deduplicates() -> None:
    skills = extract_skills(
        title="Senior Backend Engineer (Python / Postgres / K8s)",
        description_text=(
            "You will build microservices using Python 3, FastAPI, PostgreSQL, psql, "
            "Kubernetes, Docker, NodeJS, React.js, C++, C#, .NET, and CI/CD on Amazon Web Services."
        ),
        tags=["postgres", "k8s", "aws", "python"],
    )
    assert skills == sorted(skills)
    for expected in (
        ".NET",
        "AWS",
        "C#",
        "C++",
        "CI/CD",
        "Docker",
        "FastAPI",
        "Kubernetes",
        "Microservices",
        "Node.js",
        "PostgreSQL",
        "Python",
        "React",
    ):
        assert expected in skills
    assert skills.count("PostgreSQL") == 1
    assert skills.count("Kubernetes") == 1
    assert get_skill_category("PostgreSQL") == "database"
    assert canonicalize_skill_token("k8s") == "Kubernetes"
    assert canonicalize_skill_token("unknown_skill_xyz") is None


def test_extract_skills_avoids_common_false_positives() -> None:
    skills = extract_skills(
        title="Operations Associate",
        description_text=(
            "We raised our Series C round and want you to go to market with swift action. "
            "You will excel at cross-functional communication, spark interest with partners, "
            "and help build next generation workflows with JavaScript and React Native."
        ),
    )
    assert "JavaScript" in skills
    assert "React Native" in skills
    # Ambiguous English words and substrings must NOT trigger false matches.
    assert "Java" not in skills
    assert "React" not in skills
    assert "Go" not in skills
    assert "C" not in skills
    assert "R" not in skills
    assert "Swift" not in skills
    assert "Excel" not in skills
    assert "Spark" not in skills
    assert "Next.js" not in skills

    # Company name "Swift Financial" with distant "Engineer" must not match Swift.
    swift_fp = extract_skills(
        title="Backend Engineer",
        description_text="Swift Financial builds payment rails. "
        + ("x " * 120)
        + "Python engineer.",
    )
    assert "Swift" not in swift_fp
    assert "Python" in swift_fp

    # Compound aliases preserve implied base skills in single-pass matching.
    compound = extract_skills(
        description_text="Experience with Ruby on Rails, SQL Server, AWS Lambda, and Tailwind CSS."
    )
    assert {
        "Ruby on Rails",
        "Ruby",
        "SQL Server",
        "SQL",
        "Serverless",
        "AWS",
        "Tailwind CSS",
        "HTML/CSS",
    }.issubset(set(compound))


def test_extract_skills_handles_context_guarded_short_languages() -> None:
    skills = extract_skills(
        title="Go Developer & Data Scientist",
        description_text=(
            "Experience with Python/R, C/C++, Apache Spark, Microsoft Excel, "
            "and iOS mobile apps written in Swift."
        ),
    )
    for expected in ("Go", "Python", "R", "C", "C++", "Spark", "Excel", "iOS", "Swift"):
        assert expected in skills

    # Exact tags resolve short tokens even without prose context.
    tag_skills = extract_skills(title="Engineer", tags=["go", "r", "c", "vue"])
    assert {"Go", "R", "C", "Vue.js"}.issubset(set(tag_skills))


@pytest.mark.parametrize(
    ("title", "skills", "tags", "expected"),
    [
        ("Senior Backend Engineer (m/w/d)", [], [], "backend_engineering"),
        ("Full-Stack TypeScript Engineer", [], [], "fullstack_engineering"),
        ("Frontend Engineer - Design Systems", [], [], "frontend_engineering"),
        ("Staff AI Engineer - Agentic Workflows", [], [], "ai_engineering"),
        ("Machine Learning Engineer", [], [], "data_science_ml"),
        ("Analytics Engineer", [], [], "data_engineering"),
        ("Business Intelligence Analyst", [], [], "data_analytics"),
        ("Site Reliability Engineer (SRE)", [], [], "devops_platform"),
        ("Application Security Engineer", [], [], "security_engineering"),
        ("QA Test Automation Engineer", [], [], "qa_testing"),
        ("Embedded Firmware Engineer", [], [], "embedded_systems"),
        ("Senior iOS Developer", [], [], "mobile_engineering"),
        ("Engineering Manager, Payments", [], [], "engineering_management"),
        ("Senior Product Manager", [], [], "product_management"),
        ("Staff Product Designer", [], [], "design_ux"),
        ("Enterprise Account Executive", [], [], "sales_gtm"),
        ("Growth Marketing Manager", [], [], "marketing"),
        ("Technical Support Engineer", [], [], "customer_success"),
        ("Financial Controller", [], [], "finance_ops"),
        ("Senior Technical Recruiter", [], [], "hr_recruiting"),
        # Generic Software Engineer disambiguated via skills.
        ("Software Engineer", ["React", "TypeScript"], [], "frontend_engineering"),
        ("Software Engineer", ["React", "PostgreSQL", "FastAPI"], [], "fullstack_engineering"),
        ("Software Engineer", [], ["fullstack"], "fullstack_engineering"),
        ("Software Engineer", [], ["full-stack"], "fullstack_engineering"),
        ("Software Engineer", ["Swift", "iOS"], [], "mobile_engineering"),
        ("Software Engineer", [], [], "software_engineering"),
        # Tag fallback for quirky title.
        ("Platform Wizard", [], ["DevOps"], "devops_platform"),
        ("Office Coordinator", [], [], "other"),
    ],
)
def test_classify_role_family(
    title: str,
    skills: list[str],
    tags: list[str],
    expected: str,
) -> None:
    assert classify_role_family(title, tags=tags, skills=skills) == expected


def test_parse_city_and_country_handles_international_and_ambiguous_codes() -> None:
    assert parse_city_and_country("London, United Kingdom") == ("London", "GB")
    assert parse_city_and_country("Berlin, DE") == ("Berlin", "DE")
    assert parse_city_and_country("München, Deutschland") == ("Munich", "DE")
    assert parse_city_and_country("Toronto, CA") == ("Toronto", "CA")
    assert parse_city_and_country("San Francisco, CA") == ("San Francisco", "US")
    assert parse_city_and_country("Austin, TX, USA") == ("Austin", "US")
    assert parse_city_and_country("Remote - UK") == (None, "GB")
    assert parse_city_and_country("Remote (UK)") == (None, "GB")
    assert parse_city_and_country("Remote (Germany)") == (None, "DE")
    assert parse_city_and_country("London (Hybrid)") == ("London", "GB")
    assert parse_city_and_country("Remote") == (None, None)
    # Known-city names must not override explicit US states/countries.
    assert parse_city_and_country("Cambridge, MA, USA") == ("Cambridge", "US")
    assert parse_city_and_country("Paris, TX") == ("Paris", "US")
    assert parse_city_and_country("Irvine, CA, USA") == ("Irvine", "US")
    assert parse_city_and_country("Berlin, DE") == ("Berlin", "DE")
    # Codes meaning both a country and a US state stay empty without confirmation.
    assert parse_city_and_country("Irvine, CA") == ("Irvine", None)
    assert parse_city_and_country("Springfield, IL") == ("Springfield", None)
    assert parse_city_and_country("Fort Wayne, IN") == ("Fort Wayne", None)
    assert parse_city_and_country("Wilmington, DE") == ("Wilmington", None)
    assert parse_city_and_country("Aachen, DE") == ("Aachen", None)
    # Preserves already-populated structured fields.
    assert parse_city_and_country(
        "Manchester",
        existing_city="Bristol",
        existing_country_code="GB",
    ) == ("Bristol", "GB")


def test_work_mode_experience_and_seniority_backfill() -> None:
    assert extract_work_mode_from_text("We work hybrid: 2 days a week in the office.") == "hybrid"
    assert extract_work_mode_from_text("This is a 100% remote role across Europe.") == "remote"
    assert extract_work_mode_from_text("This position is fully on-site in London.") == "onsite"
    assert extract_work_mode_from_text("Great team and benefits.") == "unknown"
    assert extract_work_mode_from_text("We are hiring engineers.", location="Remote") == "remote"
    assert extract_work_mode_from_text("Great team.", location="Remote - UK") == "remote"
    assert extract_work_mode_from_text("This role is not remote.") == "onsite"
    assert extract_work_mode_from_text("A non-remote position in Berlin.") == "onsite"
    # Technical prose ("hybrid cloud", "remote servers") must not trigger false work modes.
    assert (
        extract_work_mode_from_text(
            "This role is fully on-site in London building hybrid cloud infrastructure."
        )
        == "onsite"
    )
    assert (
        extract_work_mode_from_text("Manage remote servers and distributed databases.") == "unknown"
    )
    assert extract_work_mode_from_text("Work mode: Hybrid") == "hybrid"
    assert extract_work_mode_from_text("Location: Remote") == "remote"

    assert extract_min_years_experience("Requires 5+ years of Python engineering experience.") == 5
    assert extract_min_years_experience("At least 3-5 years working with distributed systems.") == 3
    assert (
        extract_min_years_experience(
            "Founded over 25 years in business! Seeking 4+ years of backend experience."
        )
        == 4
    )
    assert extract_min_years_experience("Founded 20 years in business serving customers.") is None
    multi_req_jd = (
        "We are looking for a senior-level engineer with 6+ years of backend engineering "
        "experience and at least 1 year of experience working with Kubernetes."
    )
    assert extract_min_years_experience(multi_req_jd) == 6
    assert infer_seniority_from_text(multi_req_jd, min_years=6) == "senior"
    # Team/mentorship mentions must not override explicit min_years requirements.
    mid_jd = (
        "You will work closely with a senior engineer and report to the tech lead. "
        "Requires 2+ years of Python experience."
    )
    assert (
        infer_seniority_from_text(mid_jd, min_years=extract_min_years_experience(mid_jd)) == "mid"
    )
    junior_jd = (
        "Great opportunity for a junior-level developer! Mentored by a senior engineer. "
        "Requires 1+ year of experience."
    )
    assert (
        infer_seniority_from_text(junior_jd, min_years=extract_min_years_experience(junior_jd))
        == "entry"
    )
    senior_intern_mention = (
        "We also run a summer internship program. Requires 6+ years of backend experience."
    )
    assert (
        infer_seniority_from_text(
            senior_intern_mention,
            min_years=extract_min_years_experience(senior_intern_mention),
        )
        == "senior"
    )

    assert infer_seniority_from_text("", min_years=1) == "entry"
    assert infer_seniority_from_text("", min_years=3) == "mid"
    assert infer_seniority_from_text("", min_years=6) == "senior"
    assert infer_seniority_from_text("", min_years=10) == "lead"
    assert infer_seniority_from_text("Looking for a senior-level engineer.") == "senior"


def test_extract_salary_from_text_handles_ranges_periods_and_formats() -> None:
    uk = extract_salary_from_text("Salary: £65,000 - £80,000 per annum plus pension.")
    assert uk is not None
    assert (uk.salary_min, uk.salary_max, uk.salary_currency, uk.salary_period) == (
        65000.0,
        80000.0,
        "GBP",
        "annual",
    )
    assert uk.salary_source == "extracted"

    shorthand = extract_salary_from_text("Compensation £60 - £75k p.a.")
    assert shorthand is not None
    assert (shorthand.salary_min, shorthand.salary_max, shorthand.salary_currency) == (
        60000.0,
        75000.0,
        "GBP",
    )

    euro_dots = extract_salary_from_text("Gehalt: €70.000 - €85.000 pro Jahr")
    assert euro_dots is not None
    assert (euro_dots.salary_min, euro_dots.salary_max, euro_dots.salary_currency) == (
        70000.0,
        85000.0,
        "EUR",
    )

    suffix = extract_salary_from_text("Base pay: 75,000 - 90,000 EUR / year")
    assert suffix is not None
    assert (suffix.salary_min, suffix.salary_max, suffix.salary_currency) == (
        75000.0,
        90000.0,
        "EUR",
    )

    day_rate = extract_salary_from_text("Contract role. Day rate: £500 - £600 per day.")
    assert day_rate is not None
    assert (day_rate.salary_min, day_rate.salary_max, day_rate.salary_period) == (
        500.0,
        600.0,
        "daily",
    )

    hourly = extract_salary_from_text("Rate: $75 - $95/hr on W2.")
    assert hourly is not None
    assert (hourly.salary_min, hourly.salary_max, hourly.salary_currency, hourly.salary_period) == (
        75.0,
        95.0,
        "USD",
        "hourly",
    )

    monthly = extract_salary_from_text("Pay: €5,500/month")
    assert monthly is not None
    assert (monthly.salary_min, monthly.salary_max, monthly.salary_period) == (
        5500.0,
        None,
        "monthly",
    )

    up_to = extract_salary_from_text("Salary up to £95,000 depending on experience.")
    assert up_to is not None
    assert (up_to.salary_min, up_to.salary_max, up_to.salary_currency) == (
        None,
        95000.0,
        "GBP",
    )

    # Benefits in following clauses/bullets must not suppress valid salary mentions.
    with_benefits = extract_salary_from_text(
        "Salary: £80,000 - £100,000 + private health insurance and learning budget."
    )
    assert with_benefits is not None
    assert (with_benefits.salary_min, with_benefits.salary_max, with_benefits.salary_currency) == (
        80000.0,
        100000.0,
        "GBP",
    )

    bullet_list = extract_salary_from_text(
        "Salary: £70,000 - £85,000\n- Private health insurance\n- Learning budget"
    )
    assert bullet_list is not None
    assert (bullet_list.salary_min, bullet_list.salary_max) == (70000.0, 85000.0)

    # Decimals on grouped numbers and repeated suffix currency ranges.
    decimals_range = extract_salary_from_text("Salary: £65,000.00 - £80,000.00 per year")
    assert decimals_range is not None
    assert (decimals_range.salary_min, decimals_range.salary_max, decimals_range.salary_period) == (
        65000.0,
        80000.0,
        "annual",
    )

    decimals_monthly = extract_salary_from_text("Pay: $5,500.00/month")
    assert decimals_monthly is not None
    assert (decimals_monthly.salary_min, decimals_monthly.salary_period) == (5500.0, "monthly")

    euro_decimals = extract_salary_from_text("Gehalt: 5.500,00 EUR / Monat")
    assert euro_decimals is not None
    assert (
        euro_decimals.salary_min,
        euro_decimals.salary_currency,
        euro_decimals.salary_period,
    ) == (
        5500.0,
        "EUR",
        "monthly",
    )

    euro_double_suffix = extract_salary_from_text("Gehalt: 70.000€ - 85.000€ pro Jahr")
    assert euro_double_suffix is not None
    assert (
        euro_double_suffix.salary_min,
        euro_double_suffix.salary_max,
        euro_double_suffix.salary_currency,
    ) == (70000.0, 85000.0, "EUR")

    # Letters immediately preceding "$" (typo without space) must not match R$/S$/C$.
    no_space_usd = extract_salary_from_text("Salary for$90,000 per year")
    assert no_space_usd is not None
    assert (no_space_usd.salary_min, no_space_usd.salary_currency) == (90000.0, "USD")


def test_extract_salary_rejects_funding_budgets_and_stipends() -> None:
    assert (
        extract_salary_from_text("We recently raised $25M in Series B funding to scale our team.")
        is None
    )
    assert extract_salary_from_text("Includes a £2,000 learning budget and $500 stipend.") is None
    assert extract_salary_from_text("Our platform drives $100M ARR across 50,000 users.") is None
    assert extract_salary_from_text("Annual $10,000 relocation allowance provided.") is None
    # Compound perk phrases with "and"/"," must remain rejected as non-salaries.
    assert extract_salary_from_text("Includes a $20,000 learning and development budget.") is None
    assert (
        extract_salary_from_text("Annual $15,000 health and wellness allowance provided.") is None
    )
    assert (
        extract_salary_from_text("Receive a $20,000 signing, relocation, and retention bonus.")
        is None
    )
    assert extract_salary_from_text("We offer a $25,000 home and office equipment budget.") is None


def test_extract_salary_uses_live_fx_currencies() -> None:
    rates = {"USD": 1.0, "TRY": 0.03}
    found = extract_salary_from_text("Salary: 500,000 TRY per year.", fx_rates=rates)
    assert found is not None
    assert (found.salary_min, found.salary_currency, found.salary_period) == (
        500000.0,
        "TRY",
        "annual",
    )

    # Without a TRY rate the same text stays unmatched.
    assert extract_salary_from_text("Salary: 500,000 TRY per year.") is None

    # English-word collisions with currency codes stay rejected by sanity bounds.
    assert extract_salary_from_text("We try 100 new things every quarter.", fx_rates=rates) is None


def test_annualize_and_normalize_salary_to_usd() -> None:
    rates = {"USD": 1.0, "GBP": 1.25, "EUR": 1.10}
    assert annualize_salary(50.0, "hourly") == 104000.0
    assert annualize_salary(500.0, "daily") == 130000.0
    assert annualize_salary(6000.0, "monthly") == 72000.0

    usd_min, usd_max, usd_mid = normalize_salary_to_usd(
        salary_min=80000.0,
        salary_max=100000.0,
        salary_currency="GBP",
        salary_period="annual",
        fx_rates=rates,
    )
    assert (usd_min, usd_max, usd_mid) == (100000.0, 125000.0, 112500.0)

    # Single-bound daily rate converts cleanly to annual USD.
    d_min, d_max, d_mid = normalize_salary_to_usd(
        salary_min=500.0,
        salary_max=None,
        salary_currency="GBP",
        salary_period="daily",
        fx_rates=rates,
    )
    assert (d_min, d_max, d_mid) == (162500.0, None, 162500.0)

    # Missing currency or period returns Nones cleanly.
    assert normalize_salary_to_usd(
        salary_min=80000.0,
        salary_max=None,
        salary_currency=None,
        salary_period="annual",
        fx_rates=rates,
    ) == (None, None, None)


def test_parse_frankfurter_payload_and_refresh_fallback(monkeypatch: MonkeyPatch) -> None:
    payload = {
        "amount": 1.0,
        "base": "USD",
        "date": "2026-12-14",
        "rates": {"GBP": 0.8, "EUR": 0.925926},
    }
    parsed = parse_frankfurter_payload(payload)
    by_code = {r.currency_code: r for r in parsed}
    assert by_code["USD"].rate_to_usd == 1.0
    assert by_code["GBP"].rate_to_usd == pytest.approx(1.25, rel=1e-5)
    assert by_code["EUR"].rate_to_usd == pytest.approx(1.08, rel=1e-4)
    assert by_code["GBP"].as_of_date == date(2026, 12, 14)

    with pytest.raises(ValueError, match="base=USD"):
        parse_frankfurter_payload({"base": "EUR", "date": "2026-12-14", "rates": {"USD": 1.1}})

    # Live fetch using MockTransport + load_or_refresh_fx_rates persistence.
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert "base=USD" in str(request.url)
        return httpx2.Response(200, json=payload)

    stored: dict[str, FxRate] = {}

    async def fake_get_fx(pool: Any) -> dict[str, FxRate]:
        _ = pool
        return dict(stored)

    async def fake_upsert_fx(pool: Any, rates: list[FxRate]) -> int:
        _ = pool
        for r in rates:
            stored[r.currency_code] = r
        return len(rates)

    monkeypatch.setattr(fx_mod, "get_fx_rates", fake_get_fx)
    monkeypatch.setattr(fx_mod, "upsert_fx_rates", fake_upsert_fx)

    async def run() -> None:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as raw_client:
            client = JobBoardHttpClient(http_client=raw_client)
            fetched = await fetch_latest_fx_rates(client)
            assert len(fetched) == 3

            now = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
            rates = await load_or_refresh_fx_rates(
                None,  # type: ignore[arg-type]
                http_client=client,
                now_fn=lambda: now,
            )
            assert rates["GBP"] == pytest.approx(1.25, rel=1e-5)
            # Baseline currencies not in payload remain available.
            assert rates["AED"] == DEFAULT_FX_RATES_TO_USD["AED"]

            # When network fails and DB already has stale rates, fallback gracefully.
            stored["GBP"] = FxRate(
                currency_code="GBP",
                rate_to_usd=1.26,
                source="frankfurter",
                as_of_date=date(2026, 12, 10),
                fetched_at=now - timedelta(hours=48),
            )
            failing_transport = httpx2.MockTransport(lambda _req: httpx2.Response(503))
            async with httpx2.AsyncClient(transport=failing_transport) as bad_raw:
                bad_client = JobBoardHttpClient(http_client=bad_raw, max_retries=0)
                fallback_rates = await load_or_refresh_fx_rates(
                    None,  # type: ignore[arg-type]
                    http_client=bad_client,
                    now_fn=lambda: now,
                )
            assert fallback_rates["GBP"] == 1.26

    asyncio.run(run())

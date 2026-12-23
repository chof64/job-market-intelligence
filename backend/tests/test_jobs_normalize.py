"""Unit tests for deterministic job normalization helpers."""

from datetime import UTC

import pytest
from pydantic import ValidationError

from data.normalize import (
    compute_posting_fingerprint,
    html_to_text,
    normalize_employment_type,
    normalize_seniority,
    normalize_work_mode,
    parse_unix_timestamp,
)
from schemas.jobs import NormalizedJobPosting


def test_html_to_text_strips_tags_scripts_and_normalizes_whitespace() -> None:
    raw = (
        "<h2>Your Role</h2>"
        "<p>Build &amp; scale APIs.&nbsp;Work closely with teams.</p>"
        "<ul><li>Python 3.12</li><li>PostgreSQL</li></ul>"
        "<script>alert('xss')</script><style>.a{color:red}</style>"
    )
    cleaned = html_to_text(raw)
    assert "Your Role" in cleaned
    assert "Build & scale APIs. Work closely with teams." in cleaned
    assert "- Python 3.12" in cleaned
    assert "- PostgreSQL" in cleaned
    assert "alert" not in cleaned
    assert "color:red" not in cleaned
    assert "<" not in cleaned


def test_fingerprint_matches_across_gender_tags_and_casing() -> None:
    fp_arbeitnow = compute_posting_fingerprint(
        company_name="Acme GmbH",
        title="Senior Backend Engineer (m/w/d)",
        location="Berlin",
    )
    fp_ashby = compute_posting_fingerprint(
        company_name="acme gmbh",
        title="Senior Backend Engineer",
        location="  berlin ",
    )
    assert fp_arbeitnow == fp_ashby


def test_fingerprint_separates_distinct_blank_location_postings() -> None:
    fp_a = compute_posting_fingerprint(
        company_name="Nebius",
        title="Senior Data Engineer",
        location=None,
        work_mode="onsite",
        description_text="Build data pipelines for European AI infrastructure.",
    )
    fp_b = compute_posting_fingerprint(
        company_name="Nebius",
        title="Senior Data Engineer",
        location="",
        work_mode="onsite",
        description_text="Own billing analytics and warehouse modeling in Amsterdam.",
    )
    assert fp_a != fp_b


def test_fingerprint_distinguishes_cpp_csharp_fsharp_and_c_titles() -> None:
    fp_cpp = compute_posting_fingerprint(
        company_name="Acme",
        title="C++ Developer",
        location="London",
    )
    fp_csharp = compute_posting_fingerprint(
        company_name="Acme",
        title="C# Developer",
        location="London",
    )
    fp_c = compute_posting_fingerprint(
        company_name="Acme",
        title="C Developer",
        location="London",
    )
    fp_fsharp = compute_posting_fingerprint(
        company_name="Acme",
        title="F# Developer",
        location="London",
    )
    assert len({fp_cpp, fp_csharp, fp_c, fp_fsharp}) == 4


def test_normalize_work_mode() -> None:
    assert normalize_work_mode(remote=True) == "remote"
    assert normalize_work_mode(remote=True, labels=["Hybrid"]) == "hybrid"
    assert normalize_work_mode(remote=False, hybrid=True) == "hybrid"
    assert normalize_work_mode(remote=False, labels=["Hybrid work"]) == "hybrid"
    assert normalize_work_mode(remote=False, labels=["Non-Remote"]) == "onsite"
    assert normalize_work_mode(labels=["Not remote"]) == "onsite"
    assert normalize_work_mode(remote=False) == "onsite"
    assert normalize_work_mode() == "unknown"


def test_normalize_employment_type_multilingual() -> None:
    assert normalize_employment_type(["Full-Time"]) == "full_time"
    assert normalize_employment_type(["Permanent contract"]) == "full_time"
    assert (
        normalize_employment_type(["Indefinite contract (unbefristeter arbeitsvertrag)"])
        == "full_time"
    )
    assert (
        normalize_employment_type(["Unbefristeter arbeitsvertrag", "berufserfahren"]) == "full_time"
    )
    assert normalize_employment_type(["Cdi - contrat à durée indéterminée"]) == "full_time"
    assert normalize_employment_type(["Part-time"]) == "part_time"
    assert normalize_employment_type(["Contract"]) == "contract"
    assert normalize_employment_type(["Fixed-term contract"]) == "contract"
    assert normalize_employment_type(["Befristeter arbeitsvertrag", "contract"]) == "contract"
    assert normalize_employment_type(["Freelancer / independent contractor"]) == "freelance"
    assert normalize_employment_type(["Werkstudent"]) == "internship"
    assert normalize_employment_type(["Unknown label"]) == "unknown"


def test_normalize_seniority_labels_and_title_fallback() -> None:
    assert normalize_seniority(["berufserfahren"]) == "senior"
    assert normalize_seniority(["mid-senior"]) == "senior"
    assert normalize_seniority(["Entry"]) == "entry"
    assert normalize_seniority(["Senior executive"]) == "executive"
    assert normalize_seniority([], title="Staff Backend Engineer") == "lead"
    assert normalize_seniority([], title="Staff Software Engineer") == "lead"
    assert normalize_seniority([], title="Staff Nurse") == "unknown"
    assert normalize_seniority([], title="Kitchen Staff") == "unknown"
    assert normalize_seniority([], title="Warehouse Staff") == "unknown"
    assert normalize_seniority([], title="Junior Data Analyst") == "entry"
    assert normalize_seniority([], title="Mid-Level Backend Engineer") == "mid"
    assert normalize_seniority([], title="Mid Software Engineer") == "mid"
    assert normalize_seniority([], title="Intermediate Data Analyst") == "mid"
    assert normalize_seniority([], title="Mid-Senior Engineer") == "senior"
    assert normalize_seniority([], title="Backend Engineer") == "unknown"


def test_parse_unix_timestamp_handles_seconds_and_milliseconds() -> None:
    ts_seconds = parse_unix_timestamp(1797233441)
    ts_millis = parse_unix_timestamp(1797233441000)
    assert ts_seconds is not None
    assert ts_millis == ts_seconds
    assert ts_seconds.tzinfo == UTC
    assert parse_unix_timestamp(None) is None
    assert parse_unix_timestamp(0) is None
    assert parse_unix_timestamp(True) is None


def test_normalized_posting_trims_country_code_and_currency() -> None:
    fp = compute_posting_fingerprint(
        company_name="Alan",
        title="Senior Backend Engineer",
        location="London",
    )
    padded = NormalizedJobPosting(
        source="arbeitnow",
        source_key="arbeitnow_uk",
        external_id="senior-backend-123",
        fingerprint=fp,
        title="Senior Backend Engineer",
        company_name="Alan",
        url="https://www.arbeitnow.co.uk/jobs/companies/alan/senior-backend-123",
        country_code=" gb ",
        salary_currency=" gbp ",
    )
    assert padded.country_code == "GB"
    assert padded.salary_currency == "GBP"

    blank = NormalizedJobPosting(
        source="arbeitnow",
        source_key="arbeitnow_uk",
        external_id="senior-backend-124",
        fingerprint=fp,
        title="Senior Backend Engineer",
        company_name="Alan",
        url="https://www.arbeitnow.co.uk/jobs/companies/alan/senior-backend-124",
        country_code="   ",
        salary_currency="    ",
    )
    assert blank.country_code is None
    assert blank.salary_currency is None

    with pytest.raises(ValidationError):
        NormalizedJobPosting(
            source="arbeitnow",
            source_key="arbeitnow_uk",
            external_id="senior-backend-125",
            fingerprint=fp,
            title="Senior Backend Engineer",
            company_name="Alan",
            url="https://www.arbeitnow.co.uk/jobs/companies/alan/senior-backend-125",
            country_code="GBR",
        )
    with pytest.raises(ValidationError):
        NormalizedJobPosting(
            source="arbeitnow",
            source_key="arbeitnow_uk",
            external_id="senior-backend-126",
            fingerprint=fp,
            title="Senior Backend Engineer",
            company_name="Alan",
            url="https://www.arbeitnow.co.uk/jobs/companies/alan/senior-backend-126",
            salary_currency="US",
        )

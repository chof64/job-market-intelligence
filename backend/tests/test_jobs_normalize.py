"""Unit tests for deterministic job normalization and cross-source merging."""

from datetime import UTC, datetime

from data.normalize import (
    compute_posting_fingerprint,
    html_to_text,
    normalize_employment_type,
    normalize_seniority,
    normalize_work_mode,
    parse_unix_timestamp,
)
from db.jobs import deduplicate_batch, merge_postings
from schemas.jobs import NormalizedJobPosting, SourceRef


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


def test_normalize_work_mode() -> None:
    assert normalize_work_mode(remote=True) == "remote"
    assert normalize_work_mode(remote=False, hybrid=True) == "hybrid"
    assert normalize_work_mode(remote=False, labels=["Hybrid work"]) == "hybrid"
    assert normalize_work_mode(remote=False) == "onsite"
    assert normalize_work_mode() == "unknown"


def test_normalize_employment_type_multilingual() -> None:
    assert normalize_employment_type(["Full-Time"]) == "full_time"
    assert normalize_employment_type(["Permanent contract"]) == "full_time"
    assert normalize_employment_type(["Indefinite contract (unbefristeter arbeitsvertrag)"]) == "full_time"
    assert normalize_employment_type(["Unbefristeter arbeitsvertrag", "berufserfahren"]) == "full_time"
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
    assert normalize_seniority([], title="Junior Data Analyst") == "entry"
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


def test_cross_source_merge_and_deduplicate_batch() -> None:
    fp = compute_posting_fingerprint(
        company_name="Alan",
        title="Senior Backend Engineer",
        location="London",
    )
    earlier = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    later = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    from_arbeitnow = NormalizedJobPosting(
        source="arbeitnow",
        source_key="arbeitnow_uk",
        external_id="senior-backend-123",
        fingerprint=fp,
        title="Senior Backend Engineer",
        company_name="Alan",
        description_text="Short summary.",
        url="https://www.arbeitnow.co.uk/jobs/companies/alan/senior-backend-123",
        location="London",
        country_code="GB",
        work_mode="unknown",
        employment_type="unknown",
        seniority="senior",
        tags=["Backend"],
        posted_at=later,
        source_refs={
            "arbeitnow_uk": SourceRef(
                source="arbeitnow",
                source_key="arbeitnow_uk",
                external_id="senior-backend-123",
                url="https://www.arbeitnow.co.uk/jobs/companies/alan/senior-backend-123",
                attribution_url="https://www.arbeitnow.co.uk",
            )
        },
    )
    from_ashby = NormalizedJobPosting(
        source="ashby",
        source_key="ashby:alan",
        external_id="bb499737",
        fingerprint=fp,
        title="Senior Backend Engineer",
        company_name="Alan",
        description_text="Detailed role description with responsibilities and benefits.",
        url="https://jobs.ashbyhq.com/alan/bb499737",
        apply_url="https://jobs.ashbyhq.com/alan/bb499737/application",
        location="London",
        city="London",
        country_code="GB",
        work_mode="hybrid",
        employment_type="full_time",
        seniority="unknown",
        department="Engineering",
        tags=["Engineering"],
        salary_min=95000.0,
        salary_max=115000.0,
        salary_currency="GBP",
        salary_period="annual",
        posted_at=earlier,
    )

    merged = merge_postings(from_arbeitnow, from_ashby)
    assert merged.description_text == from_ashby.description_text
    assert merged.apply_url == from_ashby.apply_url
    assert merged.city == "London"
    assert merged.department == "Engineering"
    assert merged.work_mode == "hybrid"
    assert merged.employment_type == "full_time"
    assert merged.seniority == "senior"
    assert merged.tags == ["Backend", "Engineering"]
    assert merged.salary_min == 95000.0
    assert merged.salary_max == 115000.0
    assert merged.salary_currency == "GBP"
    assert merged.salary_period == "annual"
    assert merged.posted_at == earlier
    assert set(merged.source_refs.keys()) == {"arbeitnow_uk", "ashby:alan"}

    # Subsequent conflicting currency does not corrupt the existing coherent salary tuple.
    conflicting_salary = from_ashby.model_copy(
        update={
            "source_key": "greenhouse:alan",
            "salary_min": 120000.0,
            "salary_max": None,
            "salary_currency": "USD",
            "salary_period": "annual",
        }
    )
    merged_again = merge_postings(merged, conflicting_salary)
    assert merged_again.salary_min == 95000.0
    assert merged_again.salary_max == 115000.0
    assert merged_again.salary_currency == "GBP"

    deduped = deduplicate_batch([from_arbeitnow, from_ashby])
    assert len(deduped) == 1
    assert set(deduped[0].source_refs.keys()) == {"arbeitnow_uk", "ashby:alan"}

"""Unit tests for the compensation period-conversion tool."""

import pytest

from schemas.jobs import SalaryPeriod as JobsSalaryPeriod
from tools.compensation import SalaryPeriod as ToolSalaryPeriod
from tools.compensation import convert_salary_period


def _call(**kwargs):  # type: ignore[no-untyped-def]
    func = convert_salary_period.func  # type: ignore[attr-defined]
    return func(**kwargs)


def test_tool_shares_schema_salary_period() -> None:
    assert ToolSalaryPeriod == JobsSalaryPeriod
    assert "daily" in ToolSalaryPeriod.__args__


def test_convert_daily_matches_annualize_convention() -> None:
    result = _call(amount=500.0, from_period="daily", to_period="annual")
    assert result["converted_amount"] == 130000.0
    assert result["annual_equivalent"] == 130000.0
    assert result["workdays_per_year"] == 260


def test_convert_annual_to_daily_round_trip() -> None:
    result = _call(amount=130000.0, from_period="annual", to_period="daily")
    assert result["converted_amount"] == 500.0


def test_convert_hourly_and_monthly_unchanged() -> None:
    assert (
        _call(amount=50.0, from_period="hourly", to_period="annual")["converted_amount"] == 104000.0
    )
    assert (
        _call(amount=8000.0, from_period="monthly", to_period="annual")["converted_amount"]
        == 96000.0
    )


def test_convert_rejects_bad_inputs() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        _call(amount=-10.0, from_period="daily")
    with pytest.raises(ValueError, match="workdays_per_year"):
        _call(amount=500.0, from_period="daily", workdays_per_year=0)

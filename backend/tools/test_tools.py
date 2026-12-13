"""Temporary local test tools for verifying LangGraph tool calling (v0.1).

These tools make zero database or external network calls and exist solely to verify
provider tool-calling wiring end to end.
"""

import math
from datetime import UTC, datetime
from typing import Any, Literal

from langchain_core.tools import tool

SalaryPeriod = Literal["hourly", "monthly", "annual"]


@tool
def get_agent_info() -> dict[str, Any]:
    """Return static metadata about the Job Market Intelligence general agent."""
    return {
        "workflow": "general",
        "scope": "jobs and the job market only",
        "database_connected": False,
        "status": "Job-scoped general assistant; job database is not connected yet.",
    }


@tool
def get_current_utc_time() -> dict[str, str]:
    """Return the current server UTC timestamp and day of the week."""
    now = datetime.now(UTC)
    return {
        "utc_iso": now.isoformat(),
        "day_of_week": now.strftime("%A"),
    }


@tool
def convert_salary_period(
    amount: float,
    from_period: SalaryPeriod,
    to_period: SalaryPeriod = "annual",
    hours_per_week: int = 40,
) -> dict[str, float | int | str]:
    """Convert compensation between hourly, monthly, and annual periods.

    Assumes 52 work weeks per year and 12 months per year.
    """
    if not math.isfinite(amount) or amount < 0:
        raise ValueError("amount must be a finite non-negative number.")
    if hours_per_week < 1 or hours_per_week > 168:
        raise ValueError("hours_per_week must be between 1 and 168.")

    annual_hours = hours_per_week * 52
    if from_period == "hourly":
        annual_amount = amount * annual_hours
    elif from_period == "monthly":
        annual_amount = amount * 12
    else:
        annual_amount = amount

    if to_period == "hourly":
        converted_amount = annual_amount / annual_hours
    elif to_period == "monthly":
        converted_amount = annual_amount / 12
    else:
        converted_amount = annual_amount

    return {
        "input_amount": round(amount, 2),
        "from_period": from_period,
        "to_period": to_period,
        "hours_per_week": hours_per_week,
        "converted_amount": round(converted_amount, 2),
        "annual_equivalent": round(annual_amount, 2),
    }

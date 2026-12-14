"""Deterministic compensation tools for the general workflow.

Pure local calculations with no database or network calls.
"""

import math
from typing import Literal

from langchain_core.tools import tool

SalaryPeriod = Literal["hourly", "monthly", "annual"]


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

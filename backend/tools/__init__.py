"""Shared LangChain tool registry for the general workflow."""

from tools.test_tools import convert_salary_period, get_agent_info, get_current_utc_time

GENERAL_TOOLS = [
    get_agent_info,
    get_current_utc_time,
    convert_salary_period,
]

__all__ = [
    "GENERAL_TOOLS",
    "convert_salary_period",
    "get_agent_info",
    "get_current_utc_time",
]

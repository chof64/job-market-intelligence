"""Shared LangChain tool registry for the general workflow."""

from langchain_core.tools import BaseTool

from api.config import Settings
from tools.test_tools import convert_salary_period, get_agent_info, get_current_utc_time
from tools.tinyfish_tools import fetch_pages, web_search

GENERAL_TOOLS = [
    get_agent_info,
    get_current_utc_time,
    convert_salary_period,
]

WEB_TOOLS = [
    web_search,
    fetch_pages,
]


def get_general_tools(settings: Settings | None = None) -> list[BaseTool]:
    """Return base tools plus TinyFish web tools when an API key is configured."""
    resolved = settings or Settings()
    if resolved.tinyfish_configured:
        return [*GENERAL_TOOLS, *WEB_TOOLS]
    return list(GENERAL_TOOLS)


__all__ = [
    "GENERAL_TOOLS",
    "WEB_TOOLS",
    "convert_salary_period",
    "fetch_pages",
    "get_agent_info",
    "get_current_utc_time",
    "get_general_tools",
    "web_search",
]

"""Shared LangChain tool registry for the general workflow."""

from langchain_core.tools import BaseTool
from psycopg_pool import AsyncConnectionPool

from api.config import Settings
from tools.compensation import convert_salary_period
from tools.market import build_market_tools
from tools.tinyfish_tools import fetch_pages, set_budget_pool, web_search

GENERAL_TOOLS = [
    convert_salary_period,
]

WEB_TOOLS = [
    web_search,
    fetch_pages,
]


def get_general_tools(
    settings: Settings | None = None,
    *,
    pool: AsyncConnectionPool | None = None,
) -> list[BaseTool]:
    """Return base tools plus Postgres market tools and TinyFish web tools when configured."""
    resolved = settings or Settings()
    tools: list[BaseTool] = list(GENERAL_TOOLS)
    if pool is not None:
        tools.extend(
            build_market_tools(
                pool,
                min_salary_sample=resolved.analysis_min_salary_sample,
            )
        )
    if resolved.tinyfish_configured:
        # Wires the centralized Postgres budget counters (None keeps
        # process-local budgets when no database is configured).
        set_budget_pool(pool)
        tools.extend(WEB_TOOLS)
    return tools


__all__ = [
    "GENERAL_TOOLS",
    "WEB_TOOLS",
    "build_market_tools",
    "convert_salary_period",
    "fetch_pages",
    "get_general_tools",
    "web_search",
]

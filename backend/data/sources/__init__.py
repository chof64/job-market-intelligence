"""Job-board source adapters and central adapter registry."""

from data.sources.arbeitnow import ArbeitnowAdapter, parse_arbeitnow_posting
from data.sources.base import FetchOptions, JobSourceAdapter
from data.sources.registry import build_default_adapters

__all__ = [
    "ArbeitnowAdapter",
    "FetchOptions",
    "JobSourceAdapter",
    "build_default_adapters",
    "parse_arbeitnow_posting",
]

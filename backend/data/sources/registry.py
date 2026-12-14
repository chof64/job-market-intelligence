"""Central registry of enabled job-board source adapters.

Adding another Arbeitnow regional domain or a new ATS adapter (Ashby,
Greenhouse, Lever, Recruitee, SmartRecruiters, Workable) only requires
implementing JobSourceAdapter and registering its configured instance(s) here.
"""

from data.http import JobBoardHttpClient
from data.sources.arbeitnow import ArbeitnowAdapter
from data.sources.base import JobSourceAdapter


def build_default_adapters(
    http_client: JobBoardHttpClient,
) -> list[JobSourceAdapter]:
    """Build the configured list of active job-board adapters."""
    return [
        ArbeitnowAdapter(
            source_key="arbeitnow_uk",
            base_url="https://www.arbeitnow.co.uk/api/job-board-api",
            display_name="Arbeitnow (.co.uk)",
            attribution_url="https://www.arbeitnow.co.uk",
            http_client=http_client,
            default_country="GB",
        ),
    ]

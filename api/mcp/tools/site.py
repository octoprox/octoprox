# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_site: one site's traffic, exit reputation and failures in a project."""

from __future__ import annotations

from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.mcp import FailureExamples, ProjectRef, SitePlaceRef, SiteRef, SiteReport, TimeRange
from api.services.failures import MAX_FAILURE_PAGE

# The failure examples to the site one answer lists.
_FAILURES = 10


async def octoprox_site(
    caller: Caller,
    project: ProjectRef,
    site: SiteRef,
    place: SitePlaceRef | None = None,
    range: TimeRange = "24h",
) -> SiteReport:
    """The site's traffic per connector, its exit reputation per connector, and the failures to it seen last."""
    runtime = caller.process.runtime
    project_id = (await runtime.runtime_view.find_project(project)).id
    split = await runtime.traffic_split_service.split(project_id, range, site=site, place=place)
    hosts = await runtime.host_metrics_service.of_project(
        project_id, range, search=split.site, limit=10
    )
    reputation = await runtime.site_reputation_service.places(project_id, split.site)
    page = await runtime.failure_log_service.page(project_id, None, count=MAX_FAILURE_PAGE)
    failures = FailureExamples.of(page, _FAILURES, host=split.site)
    return SiteReport.of(range, split, hosts, reputation, failures)


SITE = ToolSpec(
    mcp_catalogue.SITE,
    octoprox_site,
    description=(
        "Why one site fails or costs much, and which connector suits it: the site's requests, successes, failures, "
        "latency and bytes per connector over the range, each connector's share of requests to it once exit "
        "reputation weighs them (for a place, when given), how blocked each connector is there, and the failures to "
        "the site seen last."
    ),
    timeout_seconds=30,
)

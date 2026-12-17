# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_tags: a project's traffic by proxy tag."""

from __future__ import annotations

from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.mcp import ConnectorRef, Limit, ProjectRef, TagSearch, TagsReport, TimeRange


async def octoprox_tags(
    caller: Caller,
    project: ProjectRef,
    connector: ConnectorRef | None = None,
    search: TagSearch | None = None,
    range: TimeRange = "24h",
    limit: Limit = 20,
) -> TagsReport:
    """The project's tags busiest first over the range, or one connector's, each with its traffic per connector."""
    runtime = caller.process.runtime
    views = runtime.runtime_view
    project_id = (await views.find_project(project)).id
    connector_id = (await views.find_connector(project_id, connector)).id if connector else None
    tags = await runtime.tag_metrics_service.of_project(
        project_id, range, connector_id=connector_id, search=search, limit=limit
    )
    return TagsReport.of(tags)


TAGS = ToolSpec(
    mcp_catalogue.TAGS,
    octoprox_tags,
    description=(
        "Traffic by proxy tag: the project's tags busiest first over the range, each with its requests, successes, "
        "failures, latency and bytes, in total and per connector. A request counts on every tag its proxy had when "
        "it went through, so tags can add up to more than the project's traffic. totals.tag_count says how many tags "
        "matched; search to reach those past the limit. List a tag's proxies with octoprox_proxies and tags."
    ),
    timeout_seconds=30,
)

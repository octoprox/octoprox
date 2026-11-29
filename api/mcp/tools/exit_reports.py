# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_report_exits: which of a project's requests a site blocked or let through, for its exit reputation."""

from __future__ import annotations

from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.exit_reports import ExitReportsResponse
from api.models.mcp import ExitReports, ProjectRef


async def octoprox_report_exits(
    caller: Caller, project: ProjectRef, reports: ExitReports
) -> ExitReportsResponse:
    """Take the reports as REST does, the project from this process's project map, so Postgres is never read."""
    runtime = caller.process.runtime
    found = runtime.project_map.find(project)
    return await runtime.exit_report_service.take(found.id, reports, caller.user)


REPORT_EXITS = ToolSpec(
    mcp_catalogue.REPORT_EXITS,
    octoprox_report_exits,
    description=(
        "Tell Octoprox which of a project's requests a site blocked (bad) or let through (good), so its exit "
        "reputation can steer requests away from exits the site blocks. Each report gives the proxy username the "
        "request used, the site, the verdict and a short reason such as captcha or 403. The exit is named by the "
        "response's X-Octoprox-Connector-Id and X-Octoprox-Exit-Ip headers, or by the -tag- in the username "
        "(octoprox_targets composes one); report a tagged request within 1-2 minutes of its answer, while the "
        "gateway's note of its exit lasts. The project's exit reputation must be on (Record or Avoid, which an editor "
        "sets). Each report is accepted or rejected on its own, and the workers check and apply the accepted ones."
    ),
)

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_overview: the install at a glance, the projects needing attention first."""

from __future__ import annotations

from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.mcp import Limit, McpTopology, Overview, TimeRange
from api.models.project import ProjectLoadResponse
from api.models.user import UserRole


async def octoprox_overview(
    caller: Caller, range: TimeRange = "24h", limit: Limit = 20
) -> Overview:
    """Every project's problems and load over the range, the install-wide lines, and for an admin the cluster."""
    runtime = caller.process.runtime
    views = await runtime.runtime_view.projects()
    load = ProjectLoadResponse.of(range, await runtime.runtime_view.load(range))
    attention = await runtime.attention.problems()
    install = await runtime.install_attention.read()
    releases = await runtime.release_service.notes(caller.user)
    admin = caller.user.role == UserRole.ADMIN
    topology = McpTopology.of(await runtime.system_service.topology()) if admin else None
    return Overview.of(
        caller.user.summary(), releases, views, load, attention, install, topology, limit
    )


OVERVIEW = ToolSpec(
    mcp_catalogue.OVERVIEW,
    octoprox_overview,
    description=(
        "Start here. The install at a glance: who you are and your role, the version, and per project its problem "
        "lines, request rate now, and requests, successes, failures and bytes over the range with a trend, the "
        "projects with the most problems first. Also the install-wide lines every role sees, such as no gateway "
        "serving or a store out of reach. An admin also gets a newer release and the processes and work streams. "
        "Follow up with octoprox_diagnose_project on a project with problems."
    ),
    timeout_seconds=30,
)

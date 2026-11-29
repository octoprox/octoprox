# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_ip: what the install knows about one exit IP."""

from __future__ import annotations

from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.geo import ExitIpFilters, LookupRequest
from api.models.mcp import IP_ROWS, IpAddress, IpProjectRef, IpReport


async def octoprox_ip(
    caller: Caller, ip: IpAddress, project: IpProjectRef | None = None
) -> IpReport:
    """Where the IP databases place one IP, who handed it out, and with a project what its sites reported."""
    runtime = caller.process.runtime
    project_id = (
        (await runtime.runtime_view.find_project(project)).id if project is not None else None
    )
    lookup = await runtime.geo_settings_service.lookup(LookupRequest(ip=ip, project_id=project_id))
    exits = await runtime.observation_history.exit_ips(
        ExitIpFilters(ip=lookup.ip, project_id=project_id), limit=IP_ROWS, offset=0
    )
    reputation = (
        await runtime.exit_ip_service.get(project_id, lookup.ip, limit=IP_ROWS)
        if project_id
        else None
    )
    return IpReport.of(lookup, exits, reputation)


IP = ToolSpec(
    mcp_catalogue.IP,
    octoprox_ip,
    description=(
        "What Octoprox knows about one exit IP: where each IP database places it (country, state, city, network, "
        "anonymity flags) against what the vendor claimed, which connectors handed it out and when, and, for a "
        "project, which sites reported it blocked or fine and whether routing avoids it there. Use it when a site "
        "blocks an IP or a vendor's location looks wrong. Pass the project whenever you know it: without one the "
        "lookup reads every connector's exits and can be slow."
    ),
    timeout_seconds=20,
)

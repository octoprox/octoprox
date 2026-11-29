# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_unquarantine: proxies let out of the quarantine their connector's rate limit put them in."""

from __future__ import annotations

from mcp.server.mcpserver.exceptions import ToolError

from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.mcp import ConnectorRef, ProjectRef, ProxyIds
from api.models.proxy import MAX_QUARANTINE_LIFTS, QuarantineLift


async def octoprox_unquarantine(
    caller: Caller,
    project: ProjectRef,
    proxy_ids: ProxyIds | None = None,
    connector: ConnectorRef | None = None,
) -> QuarantineLift:
    """Lift the quarantines of the proxies named, or of the connector's, as REST's unquarantine does, each recorded in
    History."""
    if (proxy_ids is None) == (connector is None):
        raise ToolError("Give proxy_ids or a connector, one of the two")
    runtime = caller.process.runtime
    project_id = (await runtime.runtime_view.find_project(project)).id
    connector_id = (
        (await runtime.runtime_view.find_connector(project_id, connector)).id if connector else None
    )
    return await runtime.proxy_service.lift_quarantines(
        project_id, caller.actor(), proxy_ids=proxy_ids or (), connector_id=connector_id
    )


UNQUARANTINE = ToolSpec(
    mcp_catalogue.UNQUARANTINE,
    octoprox_unquarantine,
    description=(
        "Let proxies out of the quarantine their connector's rate limit put them in, and empty their rate windows, "
        f"so gateways route to them again within seconds. Give up to {MAX_QUARANTINE_LIFTS} proxy ids, as "
        "octoprox_connectors lists one connector's quarantined proxies, or a connector to lift up to "
        f"{MAX_QUARANTINE_LIFTS} of its quarantined proxies, the longest left first. Says which were lifted, which "
        "were not quarantined or not found, and how many of the connector's stay quarantined. Each lift is recorded "
        "in the proxy's History. A proxy that trips the rate limit again is quarantined again."
    ),
)

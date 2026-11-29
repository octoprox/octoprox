# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_set_connector: one of a project's connectors paused, resumed or weighed anew."""

from __future__ import annotations

from mcp.server.mcpserver.exceptions import ToolError

from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.mcp import ConnectorChange, ConnectorRef, ProjectRef, Weight


async def octoprox_set_connector(
    caller: Caller,
    project: ProjectRef,
    connector: ConnectorRef,
    enabled: bool | None = None,
    weight: Weight | None = None,
) -> ConnectorChange:
    """Pause or resume the connector and set its weight as an edit in the UI does; the change, with the connector's
    share of requests read after it."""
    if enabled is None and weight is None:
        raise ToolError("Give enabled, weight or both")
    runtime = caller.process.runtime
    project_id = (await runtime.runtime_view.find_project(project)).id
    connector_id = (await runtime.runtime_view.find_connector(project_id, connector)).id
    adjustment = await runtime.connector_service.adjust(
        project_id, connector_id, caller.actor(), enabled=enabled, weight=weight
    )
    split = await runtime.traffic_split_service.split(project_id, "1h")
    return ConnectorChange.of(adjustment, split.share_of(connector_id))


SET_CONNECTOR = ToolSpec(
    mcp_catalogue.SET_CONNECTOR,
    octoprox_set_connector,
    description=(
        "Pause or resume one of a project's connectors (enabled), or set its routing weight, 1-100, against the "
        "project's other connectors, as an edit in the UI does: the same History entry and the same follow-up runs. "
        "A paused connector takes no new requests. Pausing a cloud connector (AWS, GCP or Azure) drains and "
        "terminates its instances, and resuming it starts new instances with new IPs, which takes minutes. Any change "
        "to a provider that syncs asks for a sync. Nothing changes when the connector already is as asked. Gives the "
        "connector before and after, what happens to a cloud connector's instances, and its expected share of "
        "requests now."
    ),
)

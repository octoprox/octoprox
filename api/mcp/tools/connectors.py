# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_connectors: a project's connectors, what they carry and cost, and one connector in depth."""

from __future__ import annotations

from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.mcp import ConnectorRef, ConnectorsReport, ProjectRef, TimeRange
from api.models.metrics import whole_days
from api.models.project import LOAD_RANGES
from api.services.errors import NotFoundError


async def octoprox_connectors(
    caller: Caller,
    project: ProjectRef,
    connector: ConnectorRef | None = None,
    range: TimeRange = "24h",
) -> ConnectorsReport:
    """The project's connectors with the traffic split and failures; one connector adds its accuracy, exits, history
    and quarantined proxies."""
    runtime = caller.process.runtime
    views = runtime.runtime_view
    project_id = (await views.find_project(project)).id
    connector_id = (
        (await views.find_connector(project_id, connector)).id if connector is not None else None
    )
    if connector_id is None:
        rows = await views.connectors(project_id)
    elif (row := await views.connector(project_id, connector_id)) is not None:
        rows = [row]
    else:
        raise NotFoundError("Connector not found")
    split = await runtime.traffic_split_service.split(project_id, range)
    failures = await runtime.failure_log_service.summary(project_id, range)
    interval, days = caller.process.settings.health_check_interval, whole_days(range)
    if connector_id is None:
        return ConnectorsReport.of(range, days, rows, interval, split, failures)
    return ConnectorsReport.of(
        range,
        days,
        rows,
        interval,
        split,
        failures,
        accuracy=await runtime.observation_history.accuracy(project_id, connector_id, days),
        exits=await runtime.observation_history.exits(project_id, connector_id, days),
        history=await runtime.metrics_service.connector_history(
            project_id, connector_id, range, bucket_seconds=LOAD_RANGES[range][1]
        ),
        quarantined=await views.quarantined_proxies(project_id, connector_id),
    )


CONNECTORS = ToolSpec(
    mcp_catalogue.CONNECTORS,
    octoprox_connectors,
    description=(
        "A project's connectors: enabled or not, weight, pool against its target, last error, traffic this period "
        "against its limit and its cost, and over the range each one's expected and observed share of requests, its "
        "successes and bytes and what they cost, with the failures by connector. Cost is the connector's price per GB "
        "times its bytes; instance hours and probe traffic are not in it. Name one connector to add how often its "
        "exits confirmed the vendor's claimed location, how often it reuses exit IPs (over whole days), its history "
        "over the range and its quarantined proxies. For a connector of fixed exits (static, list, port or cloud), "
        "accuracy covers the IPs its proxies hold now and exits.pool counts them; reuse there only counts proxies "
        "recreated for an IP they had before."
    ),
    timeout_seconds=45,
)

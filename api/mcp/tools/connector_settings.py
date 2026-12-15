# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_set_connector: one of a project's connectors paused, resumed, weighed anew or given other settings."""

from __future__ import annotations

from mcp.server.mcpserver.exceptions import ToolError

from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.mcp import (
    ConnectorChange,
    ConnectorRef,
    Countries,
    HealthCheckChange,
    MaxProxies,
    ProjectRef,
    RateLimitChange,
    TrafficSettings,
    UdpSwitch,
    Weight,
)


async def octoprox_set_connector(
    caller: Caller,
    project: ProjectRef,
    connector: ConnectorRef,
    enabled: bool | None = None,
    weight: Weight | None = None,
    max_proxies: MaxProxies | None = None,
    countries: Countries | None = None,
    rate_limit: RateLimitChange | None = None,
    health_check_interval: HealthCheckChange | None = None,
    traffic: TrafficSettings | None = None,
    udp_enabled: UdpSwitch | None = None,
) -> ConnectorChange:
    """Set the settings given as an edit in the UI does; the settings before and after, with the connector's share of
    requests read after it."""
    asked = (enabled, weight, max_proxies, countries, rate_limit, health_check_interval, traffic, udp_enabled)
    if all(setting is None for setting in asked):
        raise ToolError("Give at least one setting to change")
    runtime = caller.process.runtime
    project_id = (await runtime.runtime_view.find_project(project)).id
    connector_id = (await runtime.runtime_view.find_connector(project_id, connector)).id
    adjustment = await runtime.connector_service.adjust(
        project_id,
        connector_id,
        caller.actor(),
        enabled=enabled,
        weight=weight,
        max_proxies=max_proxies,
        countries=countries,
        rate_limit=rate_limit if rate_limit is None or rate_limit == "off" else rate_limit.given(),
        health_check_interval=health_check_interval,
        traffic=traffic.given() if traffic is not None else None,
        udp_enabled=udp_enabled,
    )
    split = await runtime.traffic_split_service.split(project_id, "1h")
    return ConnectorChange.of(adjustment, split.share_of(connector_id))


SET_CONNECTOR = ToolSpec(
    mcp_catalogue.SET_CONNECTOR,
    octoprox_set_connector,
    description=(
        "Change one of a project's connectors as an edit in the UI does, with the same History entry and the same "
        "follow-up runs: pause or resume it (enabled), set its routing weight (1-100, against the project's other "
        "connectors), its Maximum proxies, its countries, its rate limit, its health check interval, its traffic "
        "settings and HTTP/3 (udp_enabled: on or off, only where its provider's YAML declares a UDP relay for a proxy "
        "type of sessions). Give only what changes: a rate limit or traffic settings change the keys given and keep "
        "the rest. "
        "A paused connector takes no new requests. Pausing a cloud connector (AWS, GCP or Azure) drains and "
        "terminates its instances, and resuming it starts new instances with new IPs, which takes minutes. A new "
        "Maximum proxies or country list on a vendor connector is applied by its next sync, asked for at once: "
        "proxies past the new maximum or outside the countries are removed. A new rate limit lets its quarantined "
        "proxies out. Nothing changes when the connector already is as asked. Gives the settings before and after, "
        "what happens to a cloud connector's instances, and its expected share of requests now."
    ),
)

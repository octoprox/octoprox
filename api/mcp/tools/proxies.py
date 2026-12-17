# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_proxies and octoprox_unquarantine: a project's proxies listed, and proxies let out of the quarantine their
connector's rate limit put them in."""

from __future__ import annotations

from mcp.server.mcpserver.exceptions import ToolError

from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.mcp import (
    MAX_PROXY_PAGE,
    PROXY_PAGE,
    ConnectorRef,
    PageSize,
    ProjectRef,
    ProxiesPage,
    ProxyCursor,
    ProxyIds,
    ProxyTags,
)
from api.models.proxy import MAX_QUARANTINE_LIFTS, QuarantineLift, clean_tags


async def octoprox_proxies(
    caller: Caller,
    project: ProjectRef,
    connector: ConnectorRef | None = None,
    tags: ProxyTags | None = None,
    after: ProxyCursor | None = None,
    page_size: PageSize = PROXY_PAGE,
    all_pages: bool = False,
) -> ProxiesPage:
    """The project's proxies, or one connector's, carrying every tag of ``tags`` when given, in id order: a page after
    ``after``, or every one with ``all_pages``."""
    views = caller.process.runtime.runtime_view
    project_id = (await views.find_project(project)).id
    connector_id = (await views.find_connector(project_id, connector)).id if connector else None
    page = await views.proxy_page(
        project_id, connector_id, after, None if all_pages else page_size, tags=clean_tags(tags or [])
    )
    return ProxiesPage.of(page)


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


PROXIES = ToolSpec(
    mcp_catalogue.PROXIES,
    octoprox_proxies,
    description=(
        "A project's proxies, or one connector's, in id order: each one's upstream address (host and port, never its "
        "username or password), tags, exit IP, country, state and city with their sources and verdicts, status, "
        "whether it is quarantined, and its requests, successes, failures, latency and bytes. tags lists only the "
        "proxies carrying every tag given. Lists a page of page_size "
        f"(default {PROXY_PAGE}, at most {MAX_PROXY_PAGE}); pass a page's next_after as after to read the next one. "
        "all_pages lists every proxy after after in one answer, which for a pool of thousands runs to megabytes. "
        "Compare two connectors by host and port: the exit IP is known only once a check or a request went through "
        "the proxy."
    ),
    timeout_seconds=45,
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

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The tools /mcp offers, as ``build_server`` registers them, in the order of the catalogue's ``MCP_TOOLS``."""

from api.mcp.tools.attention import MUTE, UNMUTE
from api.mcp.tools.connector_settings import SET_CONNECTOR
from api.mcp.tools.connectors import CONNECTORS
from api.mcp.tools.diagnose import DIAGNOSE
from api.mcp.tools.exit_reports import REPORT_EXITS
from api.mcp.tools.failures import FAILURES
from api.mcp.tools.ip import IP
from api.mcp.tools.overview import OVERVIEW
from api.mcp.tools.proxies import PROXIES, UNQUARANTINE
from api.mcp.tools.site import SITE
from api.mcp.tools.spec import ToolSpec
from api.mcp.tools.tags import TAGS
from api.mcp.tools.targets import TARGETS
from api.models.mcp_catalogue import MCP_TOOLS

_BY_TOOL = {
    spec.tool: spec
    for spec in (
        CONNECTORS,
        PROXIES,
        DIAGNOSE,
        FAILURES,
        IP,
        OVERVIEW,
        SITE,
        TAGS,
        TARGETS,
        REPORT_EXITS,
        MUTE,
        UNMUTE,
        UNQUARANTINE,
        SET_CONNECTOR,
    )
}

TOOLS: tuple[ToolSpec, ...] = tuple(_BY_TOOL[tool] for tool in MCP_TOOLS)

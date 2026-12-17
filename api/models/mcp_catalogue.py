# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The tools /mcp offers, as plain data that needs no MCP library: each one's name, title, lowest role and hints."""

from __future__ import annotations

from dataclasses import dataclass

from api.models.user import UserRole


@dataclass(frozen=True)
class McpTool:
    """One tool of /mcp: its name and title, the lowest role that may call it, and what a call does."""

    name: str
    title: str
    min_role: UserRole
    # Whether a call changes anything; a read changes nothing, so it is never destructive and always idempotent.
    changes: bool = False
    # A change that may end what is hard to get back, such as a cloud connector's instances.
    destructive: bool = False
    # Calling it again with the same arguments changes nothing more.
    idempotent: bool = True

    def visible_to(self, role: UserRole) -> bool:
        """Whether a caller of ``role`` sees and may call the tool: its lowest role or a higher one."""
        return _ROLES.index(role) >= _ROLES.index(self.min_role)


# The roles from the lowest up.
_ROLES = (UserRole.VIEWER, UserRole.EDITOR, UserRole.ADMIN)

OVERVIEW = McpTool("octoprox_overview", "Install overview", UserRole.VIEWER)
DIAGNOSE = McpTool("octoprox_diagnose_project", "Diagnose a project", UserRole.VIEWER)
FAILURES = McpTool("octoprox_failures", "Failure examples", UserRole.VIEWER)
CONNECTORS = McpTool("octoprox_connectors", "Connectors and cost", UserRole.VIEWER)
PROXIES = McpTool("octoprox_proxies", "List proxies", UserRole.VIEWER)
TAGS = McpTool("octoprox_tags", "Traffic by tag", UserRole.VIEWER)
SITE = McpTool("octoprox_site", "One site's traffic", UserRole.VIEWER)
TARGETS = McpTool("octoprox_targets", "Where requests can go", UserRole.VIEWER)
IP = McpTool("octoprox_ip", "Exit IP lookup", UserRole.VIEWER)
# Any role may report exits, as on REST: a report is an observation and changes no setting.
REPORT_EXITS = McpTool(
    "octoprox_report_exits", "Report exits", UserRole.VIEWER, changes=True, idempotent=False
)
MUTE = McpTool("octoprox_mute", "Mute a line", UserRole.EDITOR, changes=True)
UNMUTE = McpTool("octoprox_unmute", "Unmute a line", UserRole.EDITOR, changes=True)
UNQUARANTINE = McpTool("octoprox_unquarantine", "Lift quarantines", UserRole.EDITOR, changes=True)
# Pausing a cloud connector drains and terminates its instances.
SET_CONNECTOR = McpTool(
    "octoprox_set_connector",
    "Change a connector's settings",
    UserRole.EDITOR,
    changes=True,
    destructive=True,
)

# Every tool, in the order tools/list shows them; the only place that order is stated.
MCP_TOOLS: tuple[McpTool, ...] = (
    OVERVIEW,
    DIAGNOSE,
    FAILURES,
    CONNECTORS,
    PROXIES,
    TAGS,
    SITE,
    TARGETS,
    IP,
    REPORT_EXITS,
    MUTE,
    UNMUTE,
    UNQUARANTINE,
    SET_CONNECTOR,
)

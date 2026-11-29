# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_mute and octoprox_unmute: a project's Needs attention lines muted for everyone in it, or unmuted."""

from __future__ import annotations

from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.attention import MuteDuration
from api.models.mcp import LineKey, McpProjectAttention, MuteLength, ProjectRef, Unmuted


async def octoprox_mute(
    caller: Caller, project: ProjectRef, key: LineKey, duration: MuteLength = MuteDuration.DAY
) -> McpProjectAttention:
    """Mute the line as an editor does on REST, recorded in the project's History; the project's lines after."""
    runtime = caller.process.runtime
    project_id = (await runtime.runtime_view.find_project(project)).id
    await runtime.attention.mute(project_id, key, duration, caller.actor())
    return McpProjectAttention.of(await runtime.attention.project(project_id))


async def octoprox_unmute(caller: Caller, project: ProjectRef, key: LineKey) -> Unmuted:
    """Unmute the line as an editor does on REST; whether a mute was removed, and the project's lines after."""
    runtime = caller.process.runtime
    project_id = (await runtime.runtime_view.find_project(project)).id
    removed = await runtime.attention.unmute(project_id, key, caller.actor())
    return Unmuted.of(removed, await runtime.attention.project(project_id))


MUTE = ToolSpec(
    mcp_catalogue.MUTE,
    octoprox_mute,
    description=(
        "Mute one of a project's Needs attention lines for everyone in the project, by the line's key as "
        "octoprox_diagnose_project lists it: for a day, a week, a month, or until the line is gone (until_clear). A "
        "muted line still shows, marked muted, but no longer counts as a problem or warning; muting it again replaces "
        "its mute. Recorded in the project's History. Gives the project's lines after the mute."
    ),
)

UNMUTE = ToolSpec(
    mcp_catalogue.UNMUTE,
    octoprox_unmute,
    description=(
        "Unmute one of a project's Needs attention lines by its key, so it counts again. Says whether a mute was "
        "removed; nothing changes when the line was not muted. A removed mute is recorded in the project's History. "
        "Gives the project's lines after."
    ),
)

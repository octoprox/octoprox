# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_diagnose_project: one project over a range, as the workers judged it."""

from __future__ import annotations

from datetime import datetime

from api.core import utc_now
from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.failures import FailureCounts
from api.models.mcp import Diagnosis, ProjectRef, TimeRange, WindowComparison
from api.models.metrics import RANGE_CONFIG, WindowTotals
from api.models.project import ProjectLoadResponse
from api.roles.api import ApiRuntime
from api.services.errors import NotFoundError


async def octoprox_diagnose_project(
    caller: Caller, project: ProjectRef, range: TimeRange = "1h"
) -> Diagnosis:
    """The project's Needs attention lines, failures, load, pool and connectors, and the range against the one before."""
    runtime = caller.process.runtime
    found = await runtime.runtime_view.find_project(project)
    view = await runtime.runtime_view.project(found.id)
    if view is None:
        raise NotFoundError("Project not found")
    load = ProjectLoadResponse.of(range, await runtime.runtime_view.load(range))
    metrics = await runtime.metrics_service.summary(found.id)
    attention = await runtime.attention.project(found.id)
    failures = await runtime.failure_log_service.summary(found.id, range)
    until = utc_now()
    span = RANGE_CONFIG[range][0]
    current = await _window(runtime, found.id, until - span, until)
    previous = await _window(runtime, found.id, until - 2 * span, until - span)
    connectors = await runtime.runtime_view.connectors(found.id)
    interval = caller.process.settings.health_check_interval
    return Diagnosis.of(
        view,
        load,
        metrics,
        attention,
        failures,
        WindowComparison.of(current, previous),
        connectors,
        interval,
    )


async def _window(
    runtime: ApiRuntime, project_id: str, since: datetime, until: datetime
) -> tuple[WindowTotals, FailureCounts]:
    """The project's flushed totals and counted failures from ``since`` up to ``until``."""
    totals = await runtime.metrics_service.totals_between(project_id, since, until)
    return totals, await runtime.failure_log_service.counts_between(project_id, since, until)


DIAGNOSE = ToolSpec(
    mcp_catalogue.DIAGNOSE,
    octoprox_diagnose_project,
    description=(
        "Why a project is failing or slow. Gives the project's Needs attention lines as the workers judged them, "
        "problems first (vendor refusals, failing connectors, traffic limits, success drops), its failures over the "
        "range by kind, vendor status and connector, its load and pool, each connector's state and last error, and "
        "the range's totals beside the range just before it. Octoprox draws no conclusion of its own: read the lines "
        "and numbers. Follow up with octoprox_failures for examples or octoprox_connectors for one connector."
    ),
    timeout_seconds=30,
)

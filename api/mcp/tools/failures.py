# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_failures: a project's failure examples, in the vendor's words."""

from __future__ import annotations

from api.core.stats import FailureKind
from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.mcp import ConnectorRef, FailureExamples, FailurePlace, HostRef, Limit, ProjectRef
from api.services.failures import MAX_FAILURE_PAGE


async def octoprox_failures(
    caller: Caller,
    project: ProjectRef,
    kind: FailureKind | None = None,
    connector: ConnectorRef | None = None,
    host: HostRef | None = None,
    place: FailurePlace | None = None,
    limit: Limit = 20,
) -> FailureExamples:
    """The project's failure examples seen last, of a kind, and of a connector, host or place when asked."""
    runtime = caller.process.runtime
    project_id = (await runtime.runtime_view.find_project(project)).id
    connector_id = (
        (await runtime.runtime_view.find_connector(project_id, connector)).id if connector else None
    )
    filtered = connector_id is not None or host is not None or place is not None
    count = MAX_FAILURE_PAGE if filtered else limit
    page = await runtime.failure_log_service.page(project_id, kind, count=count)
    return FailureExamples.of(page, limit, connector_id=connector_id, host=host, place=place)


FAILURES = ToolSpec(
    mcp_catalogue.FAILURES,
    octoprox_failures,
    description=(
        "A project's failure examples, the ones seen last first: what failed, the status the client got, the vendor's "
        "status and words, the step it failed in, the connector, the target and place, how many times it happened and "
        "when. Narrow by kind, connector, host or place; with a connector, host or place the newest 1000 examples are "
        "scanned and matched and scanned say how many."
    ),
    timeout_seconds=15,
)

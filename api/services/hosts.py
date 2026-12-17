# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Host metrics (the Hosts page): where a project's traffic went over a window, by destination host and connector."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from api.core.stats import HOST_OVERFLOW, normalize_host
from api.db.repository import HostMetricsRepository
from api.models.metrics import (
    MAX_BREAKDOWN_SERIES,
    HostConnectorMetrics,
    HostMetrics,
    HostsConnector,
    HostSeries,
    HostSeriesPoint,
    HostsHistoryResponse,
    HostsResponse,
    HostsTotals,
    TrafficCounts,
)
from api.services.breakdown import BreakdownMetricsService

if TYPE_CHECKING:
    from api.db.session import SessionFactory
    from api.models.metrics import MetricsRange


class HostMetricsService(BreakdownMetricsService):
    """Reads a project's requested hosts over a window, busiest first, in total and over time.

    Args:
        enabled: Whether per-host counting is on at all (``metrics.hosts.enabled``), which every answer tells.
    """

    repository = HostMetricsRepository
    overflow = HOST_OVERFLOW

    def __init__(self, session_factory: SessionFactory, *, enabled: bool) -> None:
        super().__init__(session_factory)
        self._enabled = enabled

    async def of_project(
        self,
        project_id: str,
        window: MetricsRange,
        *,
        connector_id: str | None = None,
        search: str | None = None,
        limit: int = 100,
    ) -> HostsResponse:
        """The hosts the project requested in ``window``, busiest first and at most ``limit``, with totals over every one
        that matched and a per-connector split; ``connector_id`` must be the project's."""
        read = await self._window(project_id, window, connector_id=connector_id, search=search, limit=limit)
        return HostsResponse(
            range=window,
            since=read.since,
            enabled=self._enabled,
            limit=limit,
            totals=HostsTotals(host_count=read.count, **TrafficCounts.fields_of(read.summary)),
            connectors=[HostsConnector(**connector) for connector in read.connectors()],
            hosts=[
                HostMetrics(
                    host=row["name"],
                    **read.traffic(row),
                    connectors=[HostConnectorMetrics(**part) for part in read.parts(row["name"])],
                )
                for row in read.rows
            ],
        )

    async def history(
        self,
        project_id: str,
        window: MetricsRange,
        *,
        connector_id: str | None = None,
        top: int = 8,
        hosts: Sequence[str] | None = None,
    ) -> HostsHistoryResponse:
        """The busiest ``top`` hosts of ``window`` (or the ``hosts`` named) over time, busiest first, the rest folded
        into one last series; every series carries every bucket, zero where quiet, so they stack without gaps."""
        # The stored form (normalize_host), each host once, in the order given.
        named = (
            list(dict.fromkeys(h for h in (normalize_host(part) for part in hosts) if h is not None))[:MAX_BREAKDOWN_SERIES]
            if hosts else None
        )
        chart = await self._chart(project_id, window, connector_id=connector_id, top=top, names=named)
        return HostsHistoryResponse(
            range=window,
            since=chart.since,
            bucket_seconds=chart.bucket_seconds,
            series=[
                HostSeries(host=name, points=[HostSeriesPoint(**point) for point in points])
                for name, points in chart.series
            ],
        )

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Stats by tag: a project's traffic over a window by proxy tag and connector, a request through a proxy with two tags
counting in both."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from api.db.repository import TagMetricsRepository
from api.models.metrics import (
    MAX_BREAKDOWN_SERIES,
    TAG_OVERFLOW,
    BreakdownConnector,
    BreakdownPoint,
    ConnectorTraffic,
    TagMetrics,
    TagSeries,
    TagsHistoryResponse,
    TagsResponse,
    TagsTotals,
    TrafficCounts,
)
from api.models.proxy import clean_tags
from api.services.breakdown import BreakdownMetricsService

if TYPE_CHECKING:
    from api.models.metrics import MetricsRange


class TagMetricsService(BreakdownMetricsService):
    """Reads a project's traffic by proxy tag over a window, busiest first, in total and over time."""

    repository = TagMetricsRepository
    overflow = TAG_OVERFLOW

    async def of_project(
        self,
        project_id: str,
        window: MetricsRange,
        *,
        connector_id: str | None = None,
        search: str | None = None,
        limit: int = 100,
    ) -> TagsResponse:
        """The tags the project's traffic went through in ``window``, busiest first and at most ``limit``, with totals over
        every one that matched and a per-connector split; ``connector_id`` must be the project's."""
        read = await self._window(
            project_id, window, connector_id=connector_id, search=search, limit=limit
        )
        return TagsResponse(
            range=window,
            since=read.since,
            limit=limit,
            totals=TagsTotals(tag_count=read.count, **TrafficCounts.fields_of(read.summary)),
            connectors=[BreakdownConnector(**connector) for connector in read.connectors()],
            tags=[
                TagMetrics(
                    tag=row["name"],
                    **read.traffic(row),
                    connectors=[ConnectorTraffic(**part) for part in read.parts(row["name"])],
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
        tags: Sequence[str] | None = None,
    ) -> TagsHistoryResponse:
        """The busiest ``top`` tags of ``window`` (or the ``tags`` named) over time, busiest first, the rest folded into
        one last series; every series carries every bucket, zero where quiet, so they stack without gaps."""
        named = clean_tags(tags)[:MAX_BREAKDOWN_SERIES] if tags else None
        chart = await self._chart(
            project_id, window, connector_id=connector_id, top=top, names=named
        )
        return TagsHistoryResponse(
            range=window,
            since=chart.since,
            bucket_seconds=chart.bucket_seconds,
            series=[
                TagSeries(tag=name, points=[BreakdownPoint(**point) for point in points])
                for name, points in chart.series
            ],
        )

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Traffic breakdowns, the Hosts page and stats by tag: where a project's traffic went over a window, by one name per row
and connector.

Sums the history the workers' metrics flushes write, so the last flush interval of traffic is not in it yet.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar

from api.core import utc_now
from api.db.repository import BreakdownMetricsRepository, ConnectorRepository, ProjectRepository
from api.models.metrics import HOST_HISTORY_BUCKETS, RANGE_CONFIG, TrafficCounts
from api.services.errors import NotFoundError

if TYPE_CHECKING:
    from api.db.session import SessionFactory
    from api.models.connector import Connector
    from api.models.metrics import MetricsRange


@dataclass(frozen=True)
class BreakdownWindow:
    """What one read of a window found: the busiest names with their split by connector, the totals over every name that
    matched, and the project's connectors."""

    since: datetime
    summary: dict[str, Any]
    rows: list[dict[str, Any]]
    breakdown: dict[str, list[dict[str, Any]]]
    project_connectors: dict[str, Connector]

    @property
    def count(self) -> int:
        """How many names matched the window."""
        return int(self.summary["count"])

    def traffic(self, row: dict[str, Any]) -> dict[str, Any]:
        """A row's counts and its shares of the window's requests and bytes, 0-100, as fields."""
        requests = self.summary["request_count"]
        total_bytes = self.summary["bytes_sent"] + self.summary["bytes_received"]
        row_bytes = row["bytes_sent"] + row["bytes_received"]
        return {
            **TrafficCounts.fields_of(row),
            "request_share": round(row["request_count"] / requests * 100, 2) if requests else 0.0,
            "bytes_share": round(row_bytes / total_bytes * 100, 2) if total_bytes else 0.0,
        }

    def parts(self, name: str) -> list[dict[str, Any]]:
        """The name's split by connector as fields, busiest first, each with its connector's name and type."""
        parts = []
        for part in self.breakdown.get(name, []):
            connector = self.project_connectors.get(part["connector_id"])
            parts.append(
                {
                    "connector_id": part["connector_id"],
                    "name": connector.name if connector else None,
                    "credential_type": connector.credential_type if connector else None,
                    **TrafficCounts.fields_of(part),
                }
            )
        return parts

    def connectors(self) -> list[dict[str, Any]]:
        """The project's connectors as fields, by name, for the filter and the legend."""
        return [
            {
                "connector_id": c.id,
                "name": c.name,
                "credential_type": c.credential_type,
                "enabled": c.enabled,
            }
            for c in sorted(self.project_connectors.values(), key=lambda c: c.name.lower())
        ]


@dataclass(frozen=True)
class BreakdownChart:
    """The names charted over a window, each with every bucket, zero where quiet, the folded rest last."""

    since: datetime
    bucket_seconds: int
    # Each name with its points as fields (timestamp and counts), busiest first.
    series: list[tuple[str, list[dict[str, Any]]]]


class BreakdownMetricsService:
    """Reads a project's traffic over a window by name and connector, busiest first, in total and over time."""

    repository: ClassVar[type[BreakdownMetricsRepository]]
    # The series every name not charted on its own is folded into.
    overflow: ClassVar[str]

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def _window(
        self,
        project_id: str,
        window: MetricsRange,
        *,
        connector_id: str | None,
        search: str | None,
        limit: int,
    ) -> BreakdownWindow:
        """The busiest ``limit`` names of ``window`` matching ``search``, with totals over every one that matched and a
        per-connector split; ``connector_id`` must be the project's."""
        delta, _limit, _bucket = RANGE_CONFIG[window]
        search = (search.strip() or None) if search else None
        async with self._session_factory() as session:
            if await ProjectRepository(session).get_by_id(project_id) is None:
                raise NotFoundError("Project not found")
            since = utc_now() - delta
            connectors = {
                c.id: c for c in await ConnectorRepository(session).get_by_project(project_id)
            }
            if connector_id is not None and connector_id not in connectors:
                raise NotFoundError("Connector not found in this project")
            repo = self.repository(session)
            summary = await repo.summary(
                project_id, since, connector_id=connector_id, search=search
            )
            rows = await repo.totals(
                project_id, since, connector_id=connector_id, search=search, limit=limit
            )
            breakdown = await repo.connector_breakdown(
                project_id, since, [row["name"] for row in rows], connector_id=connector_id
            )
        return BreakdownWindow(since, summary, rows, breakdown, connectors)

    async def _chart(
        self,
        project_id: str,
        window: MetricsRange,
        *,
        connector_id: str | None,
        top: int,
        names: list[str] | None,
    ) -> BreakdownChart:
        """The busiest ``top`` names of ``window``, or the ``names`` given, over time, the rest folded into one last
        series; every series carries every bucket, so they stack without gaps."""
        delta, _limit, _bucket = RANGE_CONFIG[window]
        bucket_seconds = HOST_HISTORY_BUCKETS[window]
        async with self._session_factory() as session:
            if await ProjectRepository(session).get_by_id(project_id) is None:
                raise NotFoundError("Project not found")
            since = utc_now() - delta
            if (
                connector_id is not None
                and await ConnectorRepository(session).get_in_project(project_id, connector_id)
                is None
            ):
                raise NotFoundError("Connector not found in this project")
            repo = self.repository(session)
            chosen = (
                names
                if names is not None
                else [
                    row["name"]
                    for row in await repo.totals(
                        project_id, since, connector_id=connector_id, limit=top
                    )
                ]
            )
            rows = await repo.history(
                project_id,
                since,
                bucket_seconds,
                chosen,
                overflow=self.overflow,
                connector_id=connector_id,
            )

        timestamps = sorted({row["timestamp"] for row in rows})
        by_series: dict[str, dict[datetime, dict[str, Any]]] = {name: {} for name in chosen}
        for row in rows:
            by_series.setdefault(row["name"], {})[row["timestamp"]] = row
        series = []
        for name in [*chosen, *(name for name in by_series if name not in chosen)]:
            points = by_series.get(name, {})
            if not points and name not in chosen:
                continue
            series.append(
                (
                    name,
                    [
                        {"timestamp": ts, **TrafficCounts.fields_of(points.get(ts, {}))}
                        for ts in timestamps
                    ],
                )
            )
        return BreakdownChart(since, bucket_seconds, series)

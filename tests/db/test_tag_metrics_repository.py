# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for the tag_metrics history: snapshots, window queries, compaction and retention by tag."""

from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.core import utc_now
from api.core.stats import MetricDelta
from api.db.models import TagMetricsModel
from api.db.repository import (
    ConnectorRepository,
    CredentialRepository,
    ProjectRepository,
    TagMetricsRepository,
)
from api.models.connector import Connector
from api.models.credential import Credential, CredentialType
from api.models.metrics import TAG_OVERFLOW
from api.models.project import Project


@pytest.fixture
def tags(db_session: AsyncSession) -> TagMetricsRepository:
    return TagMetricsRepository(db_session)


async def _project(
    project_repo: ProjectRepository,
    credential_repo: CredentialRepository,
    connector_repo: ConnectorRepository,
    session: AsyncSession,
) -> tuple[Project, Connector, Connector]:
    project = Project(name="Tags Project", username="tags_user", password="pass")
    await project_repo.create(project)
    credential = Credential(
        name="Cred", type=CredentialType.STATIC_PROXY_PROVIDER, project_id=project.id, config={}
    )
    await credential_repo.create(credential)
    connectors = []
    for name in ("Webshare", "Oxylabs"):
        connector = Connector(
            name=name,
            credential_id=credential.id,
            credential_type=CredentialType.STATIC_PROXY_PROVIDER,
            project_id=project.id,
            config={},
        )
        await connector_repo.create(connector)
        connectors.append(connector)
    await session.commit()
    return project, connectors[0], connectors[1]


def _delta(requests: int, *, failures: int = 0, received: int = 100) -> MetricDelta:
    return MetricDelta(
        request_count=requests,
        success_count=requests - failures,
        failure_count=failures,
        latency_sum_ms=100.0 * (requests - failures),
        bytes_sent=10,
        bytes_received=received,
    )


class TestTagMetrics:
    async def test_snapshots_read_back_by_tag_with_the_split_by_connector(
        self,
        tags: TagMetricsRepository,
        project_repo: ProjectRepository,
        credential_repo: CredentialRepository,
        connector_repo: ConnectorRepository,
        db_session: AsyncSession,
    ) -> None:
        project, webshare, oxylabs = await _project(
            project_repo, credential_repo, connector_repo, db_session
        )
        dropped = await tags.save_snapshots(
            {
                (project.id, webshare.id, "kameleon"): _delta(4, failures=1),
                (project.id, oxylabs.id, "kameleon"): _delta(2),
                # A colon in a tag is kept whole.
                (project.id, oxylabs.id, "team:ops"): _delta(1),
                (project.id, "gone-connector", "kameleon"): _delta(9),
            }
        )
        await db_session.commit()
        since = utc_now() - timedelta(hours=1)

        assert dropped == [(project.id, "gone-connector", "kameleon")]
        rows = await tags.totals(project.id, since)
        assert [(r["name"], r["request_count"], r["connector_count"]) for r in rows] == [
            ("kameleon", 6, 2),
            ("team:ops", 1, 1),
        ]
        assert (await tags.summary(project.id, since))["count"] == 2
        split = await tags.connector_breakdown(project.id, since, ["kameleon"])
        assert [(part["connector_id"], part["request_count"]) for part in split["kameleon"]] == [
            (webshare.id, 4),
            (oxylabs.id, 2),
        ]
        series = await tags.history(project.id, since, 3600, ["kameleon"], overflow=TAG_OVERFLOW)
        assert {(r["name"], r["request_count"]) for r in series} == {
            ("kameleon", 6),
            (TAG_OVERFLOW, 1),
        }

    async def test_compaction_keeps_a_series_per_tag_and_retention_drops_old_rows(
        self,
        tags: TagMetricsRepository,
        project_repo: ProjectRepository,
        credential_repo: CredentialRepository,
        connector_repo: ConnectorRepository,
        db_session: AsyncSession,
    ) -> None:
        project, webshare, _oxylabs = await _project(
            project_repo, credential_repo, connector_repo, db_session
        )
        base = utc_now().replace(minute=0, second=0, microsecond=0) - timedelta(days=2)
        for minute in range(10):
            for tag in ("eu", "us"):
                db_session.add(
                    TagMetricsModel(
                        project_id=project.id,
                        connector_id=webshare.id,
                        tag=tag,
                        timestamp=base + timedelta(minutes=minute),
                        request_count=1,
                        success_count=1,
                        granularity=60,
                    )
                )
        db_session.add(
            TagMetricsModel(
                project_id=project.id,
                connector_id=webshare.id,
                tag="eu",
                timestamp=utc_now() - timedelta(days=100),
                request_count=1,
                success_count=1,
                granularity=3600,
            )
        )
        await db_session.commit()

        compacted = await tags.compact(project.id, utc_now() - timedelta(hours=24), 60, 3600)
        deleted = await tags.delete_older_than(project.id, utc_now() - timedelta(days=90))
        await db_session.commit()

        assert (compacted, deleted) == (20, 1)
        hourly = (
            await db_session.execute(
                select(TagMetricsModel.tag, func.sum(TagMetricsModel.request_count))
                .where(
                    TagMetricsModel.project_id == project.id, TagMetricsModel.granularity == 3600
                )
                .group_by(TagMetricsModel.tag)
            )
        ).all()
        assert sorted(hourly) == [("eu", 10), ("us", 10)]

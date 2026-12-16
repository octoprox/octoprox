# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for the provider service's descriptor edits against the real Postgres and Redis test containers: the syncs an
edit asks the workers for, read off the job streams."""

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.core.audit import Actor
from api.core.roles import JobKind
from api.db.redis import RedisClient
from api.db.streams import ChangeLog
from api.jobs.queue import JobQueue
from api.models.connector import ConnectorCreate
from api.models.credential import CredentialCreate
from api.models.project import Project
from api.models.provider import ProviderCreate, ProviderUpdate
from api.providers.registry import ProviderRegistry
from api.providers.store import ProviderStore
from api.services.connectors import ConnectorService
from api.services.credentials import CredentialService
from api.services.providers import ProviderService
from tests.conftest import queued_job_keys

# A custom provider of one session type, which syncs.
ACME: dict[str, Any] = {
    "id": "acme",
    "name": "Acme",
    "credential_fields": [{"key": "username", "label": "User", "required": True}],
    "connector_fields": [{"key": "num_proxies", "label": "N", "type": "number", "default": 1, "min": 1}],
    "proxy_types": [
        {
            "key": "res",
            "label": "Res",
            "mode": "session",
            "host": "gw.acme.test",
            "port": 9000,
            "username": "{credential.username}-{session_id}",
        }
    ],
}


@pytest.fixture
def provider_service(
    sessions: async_sessionmaker[AsyncSession], jobs: JobQueue, registry: ProviderRegistry, change_log: ChangeLog
) -> ProviderService:
    return ProviderService(sessions, jobs, ProviderStore(registry, sessions), changes=change_log)


class TestEdit:
    async def test_an_edit_syncs_the_providers_enabled_connectors(
        self,
        provider_service: ProviderService,
        credential_service: CredentialService,
        connector_service: ConnectorService,
        project: Project,
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        """Their proxies are rendered from the descriptor, so they follow the edit at that sync."""
        await provider_service.create(ProviderCreate(spec=ACME), actor)
        credential = await credential_service.create(
            project.id, CredentialCreate(name="Acme", type="acme", config={"username": "alice"}), actor
        )
        used = await connector_service.create(
            project.id, ConnectorCreate(name="Used", credential_id=credential.id, config={"num_proxies": 1}), actor
        )
        await connector_service.create(
            project.id,
            ConnectorCreate(name="Off", credential_id=credential.id, config={"num_proxies": 1}, enabled=False),
            actor,
        )
        await redis_client.client.flushdb()

        # Saved as it was: nothing renders differently.
        await provider_service.update("acme", ProviderUpdate(spec=ACME), actor)
        assert await queued_job_keys(redis_client, JobKind.SYNC) == []

        moved = {**ACME, "proxy_types": [{**ACME["proxy_types"][0], "host": "gw2.acme.test"}]}
        await provider_service.update("acme", ProviderUpdate(spec=moved), actor)
        assert await queued_job_keys(redis_client, JobKind.SYNC) == [used.id]

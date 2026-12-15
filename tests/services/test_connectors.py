# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for the connector service against the real Postgres and Redis test containers.

A static connector, an Oxylabs session pool (a provider that syncs) and an AWS one (a cloud connector the scale job
manages) stand for the ways a write continues, read off the changes, runtime and job streams.
"""

import time
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.attention.requests import AlertChecks
from api.core import utc_now
from api.core.audit import Actor
from api.core.roles import JobKind
from api.db.redis import (
    AUTOSCALER_STATE_KEY,
    QUARANTINE_KEY,
    SCALE_CREATING_KEY,
    TRAFFIC_BLOCKED_KEY,
    TRAFFIC_PENDING_KEY,
    RedisClient,
)
from api.db.repository import ConnectorRepository, CredentialRepository, ProxyRepository
from api.db.streams import ChangeKind
from api.jobs.queue import JobQueue
from api.models.audit import MASK
from api.models.connector import Connector, ConnectorCreate, ConnectorUpdate
from api.models.countries import CountryRole
from api.models.credential import Credential, CredentialCreate
from api.models.project import Project
from api.models.proxy import Proxy, ProxyStatus
from api.providers.registry import ProviderRegistry
from api.providers.sdk.descriptor import UdpRelay
from api.services.connectors import ConnectorService
from api.services.credentials import CredentialService
from api.services.errors import (
    InvalidConfigError,
    NameConflictError,
    NotFoundError,
    WriteRejectedError,
)
from tests.conftest import queued_job_keys
from tests.providers.udp import with_udp
from tests.services.conftest import (
    ACTOR_NAME,
    AWS,
    OXYLABS_DYNAMIC,
    OXYLABS_POOL,
    STATIC,
    Connect,
    Executed,
    Provider,
    Witness,
    announced,
    audit_entries,
    audit_text,
    forget_announcements,
    runtime_entries,
)

# A rate limit config the validator accepts.
RATE_LIMIT = {"max_requests": 10, "window_seconds": 60, "quarantine_seconds_min": 60, "quarantine_seconds_max": 120}
# A traffic config with a block, a price and a warning line, each field away from its default.
LIMITED = {"limit_bytes": 1000, "action": "block", "reset_day": 2, "warn_percent": 70, "price_per_gb": 1.5, "currency": "EUR"}
# A Bright Data zone: its password is the one secret a built-in connector config holds.
ZONE = {"zone_name": "residential_1", "zone_password": "zone-secret-1", "proxy_type": "residential"}


async def stored(sessions: async_sessionmaker[AsyncSession], connector_id: str) -> Connector | None:
    async with sessions() as session:
        return await ConnectorRepository(session).get_by_id(connector_id)


async def pending_marks(redis_client: RedisClient) -> dict[str, str]:
    """The connectors marked waiting for a traffic decision, with when it was asked (ISO)."""
    return await redis_client.client.hgetall(TRAFFIC_PENDING_KEY)


@pytest.fixture
async def bright_data(project: Project, sessions: async_sessionmaker[AsyncSession]) -> Credential:
    """A Bright Data credential as its vendor check leaves it, stored without asking the vendor."""
    credential = Credential(
        name="Bright", type="brightdata", project_id=project.id, config={"token": "T", "customer_id": "c_777"}
    )
    async with sessions() as session:
        await CredentialRepository(session).create(credential)
        await session.commit()
    return credential


async def add_proxies(
    sessions: async_sessionmaker[AsyncSession],
    connector: Connector,
    count: int,
    status: ProxyStatus = ProxyStatus.HEALTHY,
) -> list[Proxy]:
    proxies = [Proxy(host=f"10.0.0.{n}", port=8080, connector_id=connector.id, status=status) for n in range(count)]
    async with sessions() as session:
        await ProxyRepository(session).bulk_create(proxies)
        await session.commit()
    return proxies


class TestCreate:
    async def test_stores_the_validated_configs(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_credential: Credential,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        connector = await connector_service.create(
            project.id,
            ConnectorCreate(
                name="ISP",
                credential_id=static_credential.id,
                config={"countries": ["de", "us"]},
                routing_config={"weight": 3},
                traffic_config={"limit_bytes": 1000, "action": "block"},
            ),
            actor,
        )

        assert connector.config == {"countries": ["DE", "US"]}
        assert (connector.weight, connector.parsed_traffic_config.limit_bytes) == (3, 1000)
        assert connector.credential_type == STATIC.type
        assert await stored(sessions, connector.id) == connector

    async def test_a_static_connector_starts_no_work(
        self, static_connector: Connector, redis_client: RedisClient
    ) -> None:
        assert await queued_job_keys(redis_client, JobKind.SYNC) == []
        assert await queued_job_keys(redis_client, JobKind.SCALE) == []
        # New, it has carried nothing: no traffic to decide on.
        assert await queued_job_keys(redis_client, JobKind.TRAFFIC) == []

    async def test_a_provider_that_syncs_is_synced_now(self, pool: Connector, redis_client: RedisClient) -> None:
        assert await queued_job_keys(redis_client, JobKind.SYNC) == [pool.id]
        assert await queued_job_keys(redis_client, JobKind.SCALE) == []

    async def test_a_cloud_connector_is_scaled_now(self, cloud: Connector, redis_client: RedisClient) -> None:
        assert await queued_job_keys(redis_client, JobKind.SCALE) == [cloud.id]
        assert await queued_job_keys(redis_client, JobKind.SYNC) == []

    async def test_invalid_configs_are_refused_and_nothing_is_stored(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_credential: Credential,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        def isp(**fields: object) -> ConnectorCreate:
            return ConnectorCreate.model_validate({"name": "ISP", "credential_id": static_credential.id, **fields})

        with pytest.raises(InvalidConfigError, match="limit_status"):
            await connector_service.create(project.id, isp(traffic_config={"limit_status": 200}), actor)
        with pytest.raises(InvalidConfigError, match="two-letter ISO 3166-1 alpha-2 code, got 'zz-top'"):
            await connector_service.create(project.id, isp(config={"countries": ["zz-top"]}), actor)

        async with sessions() as session:
            assert await ConnectorRepository(session).get_by_project(project.id) == []

    async def test_the_credential_must_exist_in_the_project(
        self,
        connector_service: ConnectorService,
        credential_service: CredentialService,
        project: Project,
        other_project: Project,
        actor: Actor,
    ) -> None:
        theirs = await credential_service.create(
            other_project.id, CredentialCreate(name="Theirs", type=STATIC.type), actor
        )

        with pytest.raises(NotFoundError, match="Credential not found"):
            await connector_service.create(project.id, ConnectorCreate(name="ISP", credential_id="nope"), actor)
        with pytest.raises(WriteRejectedError, match="Credential does not belong to this project"):
            await connector_service.create(project.id, ConnectorCreate(name="ISP", credential_id=theirs.id), actor)
        with pytest.raises(NotFoundError, match="Project not found"):
            await connector_service.create("nope", ConnectorCreate(name="ISP", credential_id=theirs.id), actor)

    async def test_names_are_unique_per_project_whatever_their_case(
        self, connector_service: ConnectorService, project: Project, static_connector: Connector, actor: Actor
    ) -> None:
        with pytest.raises(NameConflictError, match="A connector named 'isp' already exists in this project"):
            await connector_service.create(
                project.id, ConnectorCreate(name="isp", credential_id=static_connector.credential_id), actor
            )


class TestUpdate:
    async def test_applies_the_fields_it_sets_and_returns_what_was_stored(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        edit = ConnectorUpdate(name="Renamed", enabled=False, routing_config={"weight": 5})

        saved = await connector_service.update(project.id, static_connector.id, edit, actor)

        assert (saved.name, saved.enabled, saved.weight) == ("Renamed", False, 5)
        assert saved.updated_at > static_connector.updated_at
        assert await stored(sessions, static_connector.id) == saved

    async def test_a_refused_edit_leaves_the_stored_connector_as_it_was(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        """Validated on a loaded copy: the name set beside a bad config does not land (today's route kept it)."""
        edit = ConnectorUpdate(name="Renamed", traffic_config={"limit_status": 200})

        with pytest.raises(InvalidConfigError, match="limit_status"):
            await connector_service.update(project.id, static_connector.id, edit, actor)

        assert await stored(sessions, static_connector.id) == static_connector

    async def test_moves_to_another_credential_of_the_project(
        self,
        connector_service: ConnectorService,
        credential_service: CredentialService,
        project: Project,
        other_project: Project,
        static_connector: Connector,
        actor: Actor,
    ) -> None:
        aws = await credential_service.create(
            project.id, CredentialCreate(name="AWS", type=AWS.type, config=AWS.credential), actor
        )
        theirs = await credential_service.create(
            other_project.id, CredentialCreate(name="Theirs", type=STATIC.type), actor
        )

        # The new config is validated for the new credential's type, and the type is read back from it.
        saved = await connector_service.update(
            project.id, static_connector.id, ConnectorUpdate(credential_id=aws.id, config=AWS.connector), actor
        )
        assert (saved.credential_id, saved.credential_type, saved.config["max_proxies"]) == (aws.id, "aws", 4)

        with pytest.raises(WriteRejectedError, match="Credential does not belong to this project"):
            await connector_service.update(
                project.id, static_connector.id, ConnectorUpdate(credential_id=theirs.id), actor
            )

    async def test_an_edit_syncs_and_scales_again(
        self,
        connector_service: ConnectorService,
        project: Project,
        pool: Connector,
        cloud: Connector,
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        await redis_client.client.flushdb()

        await connector_service.update(
            project.id, pool.id, ConnectorUpdate(config={**OXYLABS_POOL.connector, "num_proxies": 3}), actor
        )
        await connector_service.update(
            project.id, cloud.id, ConnectorUpdate(config={**AWS.connector, "max_proxies": 6}), actor
        )

        assert await queued_job_keys(redis_client, JobKind.SYNC) == [pool.id]
        assert await queued_job_keys(redis_client, JobKind.SCALE) == [cloud.id]

    async def test_a_rate_limit_change_lifts_the_connectors_quarantines(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        static_credential: Credential,
        sessions: async_sessionmaker[AsyncSession],
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        """They were tripped under limits that no longer apply.

        Today's update compared the cached connector with itself, so it never lifted them.
        """
        other = await connector_service.create(
            project.id, ConnectorCreate(name="Other", credential_id=static_credential.id), actor
        )
        ours = await add_proxies(sessions, static_connector, 2)
        theirs = await add_proxies(sessions, other, 1)
        until = time.time() + 600
        await redis_client.client.zadd(QUARANTINE_KEY, {p.id: until for p in [*ours, *theirs]})

        # Another edit leaves them quarantined, and says nothing on the runtime stream.
        await connector_service.update(project.id, static_connector.id, ConnectorUpdate(name="Renamed"), actor)
        assert await redis_client.client.zcard(QUARANTINE_KEY) == 3
        assert await runtime_entries(redis_client) == []

        await connector_service.update(
            project.id, static_connector.id, ConnectorUpdate(rate_limit_config=RATE_LIMIT), actor
        )

        assert await redis_client.client.zrange(QUARANTINE_KEY, 0, -1) == [theirs[0].id]
        # The controller is told, so gateways route to them again at once; two proxies, so no one ref.
        assert await runtime_entries(redis_client) == [("quarantine", "")]

    async def test_the_lift_and_its_runtime_entry_go_in_one_multi(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        sessions: async_sessionmaker[AsyncSession],
        redis_client: RedisClient,
        pipelines: Executed,
        actor: Actor,
    ) -> None:
        """Never one without the other: an entry without the lift, or a lift the controller is never told of."""
        (proxy,) = await add_proxies(sessions, static_connector, 1)
        await redis_client.client.zadd(QUARANTINE_KEY, {proxy.id: time.time() + 600})

        await connector_service.update(
            project.id, static_connector.id, ConnectorUpdate(rate_limit_config=RATE_LIMIT), actor
        )

        # The project's alert check follows, a MULTI of its own.
        assert pipelines == [(True, ["ZREM", "XADD"]), (True, ["HSET", "EXPIRE", "XADD"])]
        assert await runtime_entries(redis_client) == [("quarantine", proxy.id)]

    async def test_a_connector_of_another_project_is_not_found(
        self, connector_service: ConnectorService, other_project: Project, static_connector: Connector, actor: Actor
    ) -> None:
        with pytest.raises(NotFoundError, match="Connector not found"):
            await connector_service.update(other_project.id, static_connector.id, ConnectorUpdate(name="Mine"), actor)
        with pytest.raises(NotFoundError, match="Connector not found"):
            await connector_service.remove(other_project.id, static_connector.id, actor)
        with pytest.raises(NotFoundError, match="Connector not found"):
            await connector_service.reset_traffic(other_project.id, static_connector.id, actor)


async def queued_runs(redis_client: RedisClient) -> dict[JobKind, list[str]]:
    """The runs asked for of each kind a connector edit may ask for."""
    kinds = (JobKind.SYNC, JobKind.SCALE, JobKind.TRAFFIC, JobKind.ALERTS)
    return {kind: await queued_job_keys(redis_client, kind) for kind in kinds}


class TestAdjust:
    async def test_a_weight_keeps_the_other_routing_keys_and_the_default_is_implied(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_credential: Credential,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        routing = {"reserved_countries": ["DE"], "domain_blacklist": ["bing.com"]}
        connector = await connector_service.create(
            project.id,
            ConnectorCreate(
                name="ISP", credential_id=static_credential.id, config={"countries": ["DE", "US"]}, routing_config=routing
            ),
            actor,
        )

        weighed = await connector_service.adjust(project.id, connector.id, actor, weight=3)
        default = await connector_service.adjust(project.id, connector.id, actor, weight=1)

        assert (weighed.changed, weighed.cloud, weighed.before.weight, weighed.after.weight) == (True, False, 1, 3)
        assert weighed.after.routing_config == {**routing, "weight": 3}
        assert default.after.routing_config == routing
        assert await stored(sessions, connector.id) == default.after
        _created, *edited = await audit_entries(sessions, connector.id)
        assert [(e.action, e.changes) for e in edited] == [
            ("updated", {"routing_config.weight": [None, 3]}),
            ("updated", {"routing_config.weight": [3, None]}),
        ]

    async def test_nothing_to_change_writes_records_and_asks_for_nothing(
        self,
        connector_service: ConnectorService,
        project: Project,
        pool: Connector,
        sessions: async_sessionmaker[AsyncSession],
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        await redis_client.client.flushdb()

        unchanged = await connector_service.adjust(project.id, pool.id, actor, enabled=True, weight=1)
        neither = await connector_service.adjust(project.id, pool.id, actor)

        assert (unchanged.changed, neither.changed) == (False, False)
        assert unchanged.before == unchanged.after == pool
        assert await stored(sessions, pool.id) == pool
        assert [e.action for e in await audit_entries(sessions, pool.id)] == ["created"]
        assert not any((await queued_runs(redis_client)).values())
        assert await announced(redis_client) == []

    async def test_a_pause_asks_for_the_runs_an_edit_in_the_ui_does(
        self,
        connector_service: ConnectorService,
        project: Project,
        cloud: Connector,
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        await redis_client.client.flushdb()
        await connector_service.update(project.id, cloud.id, ConnectorUpdate(enabled=False), actor)
        by_edit = (await queued_runs(redis_client), await announced(redis_client))
        await connector_service.update(project.id, cloud.id, ConnectorUpdate(enabled=True), actor)
        await redis_client.client.flushdb()

        paused = await connector_service.adjust(project.id, cloud.id, actor, enabled=False)

        assert (paused.changed, paused.cloud, paused.before.enabled, paused.after.enabled) == (True, True, True, False)
        # The scale run drains and terminates its instances.
        assert (await queued_runs(redis_client), await announced(redis_client)) == by_edit
        assert by_edit[0][JobKind.SCALE] == [cloud.id] and by_edit[0][JobKind.ALERTS] == [project.id]

    async def test_resuming_a_provider_that_syncs_asks_for_a_sync(
        self,
        connector_service: ConnectorService,
        project: Project,
        pool: Connector,
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        await connector_service.adjust(project.id, pool.id, actor, enabled=False)
        await redis_client.client.flushdb()

        await connector_service.adjust(project.id, pool.id, actor, enabled=True)

        assert await queued_job_keys(redis_client, JobKind.SYNC) == [pool.id]

    async def test_a_connector_being_deleted_or_of_another_project_is_refused(
        self,
        connector_service: ConnectorService,
        project: Project,
        other_project: Project,
        static_connector: Connector,
        cloud: Connector,
        actor: Actor,
    ) -> None:
        await connector_service.remove(project.id, cloud.id, actor)

        with pytest.raises(WriteRejectedError, match="being deleted"):
            await connector_service.adjust(project.id, cloud.id, actor, enabled=True)
        with pytest.raises(NotFoundError, match="Connector not found"):
            await connector_service.adjust(other_project.id, static_connector.id, actor, enabled=False)


class TestUdp:
    """HTTP/3 (UDP) on a connector: only a proxy type of sessions whose provider's YAML declares a relay takes it."""

    async def test_an_adjustment_turns_it_on_and_off_with_history_and_shows_the_relay(
        self,
        connector_service: ConnectorService,
        connect: Connect,
        project: Project,
        registry: ProviderRegistry,
        sessions: async_sessionmaker[AsyncSession],
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        with_udp(registry, port=12000, username_suffix="-requireUdp-true")
        gateway = await connect(project, "Gateway", OXYLABS_DYNAMIC)

        added = await connector_service.adjust(project.id, gateway.id, actor, udp_enabled=True)
        await redis_client.client.flushdb()
        same = await connector_service.adjust(project.id, gateway.id, actor, udp_enabled=True)
        announced_by_same = await announced(redis_client)
        off = await connector_service.adjust(project.id, gateway.id, actor, udp_enabled=False)

        assert (added.changed, added.before.udp_enabled, added.after.udp_enabled) == (True, False, True)
        assert added.udp == UdpRelay(port=12000, username_suffix="-requireUdp-true")
        assert (same.changed, announced_by_same) == (False, [])
        assert (off.changed, off.after.udp_enabled) == (True, False)
        assert await stored(sessions, gateway.id) == off.after
        _created, *edited = await audit_entries(sessions, gateway.id)
        assert [e.changes for e in edited] == [{"udp_enabled": [False, True]}, {"udp_enabled": [True, False]}]

    async def test_a_pool_takes_it_on_create_and_a_cloud_or_static_connector_is_refused(
        self,
        connector_service: ConnectorService,
        connect: Connect,
        project: Project,
        registry: ProviderRegistry,
        static_connector: Connector,
        cloud: Connector,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        with_udp(registry)
        pool = await connect(project, "Pool", OXYLABS_POOL, udp_enabled=True)

        with pytest.raises(InvalidConfigError, match="AWS cannot take HTTP/3 \\(UDP\\): its cloud instances run Squid"):
            await connector_service.adjust(project.id, cloud.id, actor, udp_enabled=True)
        with pytest.raises(InvalidConfigError, match="ISP cannot take HTTP/3 \\(UDP\\): it is a static connector"):
            await connector_service.update(project.id, static_connector.id, ConnectorUpdate(udp_enabled=True), actor)

        assert pool.udp_enabled
        assert (await stored(sessions, cloud.id), await stored(sessions, static_connector.id)) == (cloud, static_connector)
        # Off needs no relay, so any connector takes it.
        assert (await connector_service.adjust(project.id, cloud.id, actor, udp_enabled=False)).changed is False

    async def test_a_provider_whose_yaml_declares_no_relay_is_refused(
        self, connector_service: ConnectorService, connect: Connect, project: Project, actor: Actor
    ) -> None:
        pool = await connect(project, "Pool", OXYLABS_POOL)

        with pytest.raises(InvalidConfigError) as refused:
            await connector_service.adjust(project.id, pool.id, actor, udp_enabled=True)

        assert str(refused.value) == (
            "Pool cannot take HTTP/3 (UDP): its provider's YAML declares no UDP relay for its proxy type. "
            "Only vendor connectors with sessions whose provider YAML declares a UDP relay (udp) can."
        )
        # Its adjustment shows no relay either.
        assert (await connector_service.adjust(project.id, pool.id, actor, weight=2)).udp is None

    async def test_only_an_edit_turning_it_on_is_checked(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        """A connector stored with HTTP/3 on that its kind cannot use (written by hand) takes any other edit, on given
        again included, and can be turned off; turning it on again is checked."""
        async with sessions() as session:
            await ConnectorRepository(session).update(static_connector.model_copy(update={"udp_enabled": True}))
            await session.commit()

        paused = await connector_service.adjust(project.id, static_connector.id, actor, enabled=False, weight=2)
        listed = await connector_service.adjust(project.id, static_connector.id, actor, countries=["DE"])
        renamed = await connector_service.update(
            project.id, static_connector.id, ConnectorUpdate(name="Renamed", udp_enabled=True), actor
        )
        cleared = await connector_service.adjust(project.id, static_connector.id, actor, udp_enabled=False)
        with pytest.raises(InvalidConfigError, match="it is a static connector"):
            await connector_service.update(project.id, static_connector.id, ConnectorUpdate(udp_enabled=True), actor)

        assert (paused.after.enabled, paused.after.weight, paused.after.udp_enabled) == (False, 2, True)
        assert (listed.after.config["countries"], listed.after.udp_enabled) == (["DE"], True)
        assert (renamed.name, renamed.udp_enabled) == ("Renamed", True)
        assert (cleared.changed, cleared.after.udp_enabled) == (True, False)

    async def test_a_switch_left_on_after_the_yaml_drops_its_relay_takes_other_edits(
        self,
        connector_service: ConnectorService,
        connect: Connect,
        project: Project,
        registry: ProviderRegistry,
        actor: Actor,
    ) -> None:
        """The routing snapshot sends no UDP through a switch without a relay, so only turning it on is refused."""
        ptype = registry.get("oxylabs")
        assert ptype is not None and ptype.descriptor is not None
        with_udp(registry)
        pool = await connect(project, "Pool", OXYLABS_POOL, udp_enabled=True)
        registry.register_descriptor(ptype.descriptor, ptype.source, ptype.origin)

        resized = await connector_service.adjust(project.id, pool.id, actor, max_proxies=3)
        edited = await connector_service.update(
            project.id,
            pool.id,
            ConnectorUpdate(config={**OXYLABS_POOL.connector, "num_proxies": 4}, udp_enabled=True),
            actor,
        )
        await connector_service.adjust(project.id, pool.id, actor, udp_enabled=False)
        with pytest.raises(InvalidConfigError, match="declares no UDP relay for its proxy type"):
            await connector_service.update(project.id, pool.id, ConnectorUpdate(udp_enabled=True), actor)

        assert (resized.after.config["num_proxies"], resized.after.udp_enabled, resized.udp) == (3, True, None)
        assert (edited.config["num_proxies"], edited.udp_enabled) == (4, True)


    async def test_the_port_rendered_for_the_connector_shows_and_one_that_is_no_port_is_refused_on_turning_on(
        self,
        connector_service: ConnectorService,
        connect: Connect,
        project: Project,
        registry: ProviderRegistry,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        """The YAML gives the port as a connector field with a default; a value that is no port takes no UDP."""
        with_udp(registry, port="{connector.udp_port|or:1080}", connector_fields=[UDP_PORT_FIELD])
        default = await connect(project, "Default", OXYLABS_DYNAMIC)
        own = await connect(project, "Own", _with_udp_port(10800))
        wrong = await connect(project, "Wrong", _with_udp_port(70000))

        shown = [await connector_service.adjust(project.id, c.id, actor, udp_enabled=True) for c in (default, own)]
        with pytest.raises(InvalidConfigError) as refused:
            await connector_service.adjust(project.id, wrong.id, actor, udp_enabled=True)
        created = ConnectorCreate(name="New", credential_id=wrong.credential_id, config=wrong.config, udp_enabled=True)
        with pytest.raises(InvalidConfigError, match="the UDP port renders to '70000'"):
            await connector_service.create(project.id, created, actor)

        assert [(a.after.udp_enabled, a.udp) for a in shown] == [
            (True, UdpRelay(port=1080)), (True, UdpRelay(port=10800))
        ]
        assert str(refused.value) == (
            "Wrong cannot take HTTP/3 (UDP): the UDP port renders to '70000', not a port from 1 to 65535."
        )
        assert await stored(sessions, wrong.id) == wrong

    async def test_a_switch_left_on_with_a_port_that_is_no_port_takes_other_edits(
        self,
        connector_service: ConnectorService,
        connect: Connect,
        project: Project,
        registry: ProviderRegistry,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        """Only turning it on is checked: a connector whose port went wrong later (a YAML edit, say) takes edits, with
        on given again as the web form sends it."""
        with_udp(registry, port="{connector.udp_port|or:1080}", connector_fields=[UDP_PORT_FIELD])
        pool = await connect(project, "Pool", _with_udp_port(70000, OXYLABS_POOL))
        async with sessions() as session:
            await ConnectorRepository(session).update(pool.model_copy(update={"udp_enabled": True}))
            await session.commit()

        resized = await connector_service.adjust(project.id, pool.id, actor, max_proxies=3, weight=2)
        edited = await connector_service.update(
            project.id, pool.id, ConnectorUpdate(config={**pool.config, "num_proxies": 4}), actor
        )
        renamed = await connector_service.update(
            project.id, pool.id, ConnectorUpdate(name="Renamed", udp_enabled=True), actor
        )
        await connector_service.adjust(project.id, pool.id, actor, udp_enabled=False)
        with pytest.raises(InvalidConfigError, match="the UDP port renders to '70000'"):
            await connector_service.update(project.id, pool.id, ConnectorUpdate(udp_enabled=True), actor)
        fixed = await connector_service.update(
            project.id, pool.id, ConnectorUpdate(config={**edited.config, "udp_port": 2080}, udp_enabled=True), actor
        )

        assert (resized.after.config["num_proxies"], resized.after.udp_enabled, resized.udp) == (3, True, None)
        assert (edited.config["num_proxies"], edited.udp_enabled) == (4, True)
        assert (renamed.name, renamed.udp_enabled) == ("Renamed", True)
        assert (fixed.config["udp_port"], fixed.udp_enabled) == (2080, True)


# A connector field holding the vendor's UDP port, with no range of its own, so a value past 65535 is stored.
UDP_PORT_FIELD: dict[str, Any] = {"key": "udp_port", "label": "UDP port", "type": "number"}


def _with_udp_port(port: int, provider: Provider = OXYLABS_DYNAMIC) -> Provider:
    """``provider`` with the connector's UDP port set to ``port``."""
    return Provider(provider.type, provider.credential, {**provider.connector, "udp_port": port})


class TestCountries:
    """Reserved and excluded countries, and the Countries page's edit of one country across connectors."""

    async def test_reservations_and_exclusions_must_fit_the_connector_list(
        self, connector_service: ConnectorService, project: Project, static_credential: Credential, actor: Actor
    ) -> None:
        def isp(name: str, **fields: object) -> ConnectorCreate:
            return ConnectorCreate.model_validate({"name": name, "credential_id": static_credential.id, **fields})

        with pytest.raises(InvalidConfigError, match="country list: DE"):
            await connector_service.create(
                project.id, isp("A", config={"countries": ["GB"]}, routing_config={"reserved_countries": ["DE"]}), actor
            )
        with pytest.raises(InvalidConfigError, match="cannot exclude any"):
            await connector_service.create(
                project.id, isp("B", config={"countries": ["GB"]}, routing_config={"excluded_countries": ["FR"]}), actor
            )
        listed = await connector_service.create(
            project.id, isp("C", config={"countries": ["GB"]}, routing_config={"reserved_countries": ["gb"]}), actor
        )
        assert listed.routing_config == {"reserved_countries": ["GB"]}
        # Taking the country off the list keeps the reservation unlisted: refused.
        with pytest.raises(InvalidConfigError, match="country list: GB"):
            await connector_service.update(project.id, listed.id, ConnectorUpdate(config={"countries": ["US"]}), actor)

    async def test_one_country_is_set_across_connectors(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_credential: Credential,
        static_connector: Connector,
        pool: Connector,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        listing = await connector_service.create(
            project.id,
            ConnectorCreate(name="UK", credential_id=static_credential.id, config={"countries": ["GB", "US"]}),
            actor,
        )

        await connector_service.set_country(
            project.id,
            "GB",
            {listing.id: CountryRole.RESERVED, pool.id: CountryRole.OFF, static_connector.id: CountryRole.SERVES},
            actor,
        )

        uk, oxy, isp = [await stored(sessions, c.id) for c in (listing, pool, static_connector)]
        assert uk is not None and oxy is not None and isp is not None
        assert (uk.config, uk.routing_config) == ({"countries": ["GB", "US"]}, {"reserved_countries": ["GB"]})
        # A connector listing none excludes the country it does not serve.
        assert oxy.routing_config == {"excluded_countries": ["GB"]} and oxy.config == pool.config
        assert isp == static_connector

        # Serving an unlisted country lists it; turning a listed one off takes it off and drops its reservation.
        await connector_service.set_country(project.id, "DE", {listing.id: CountryRole.SERVES}, actor)
        await connector_service.set_country(
            project.id, "GB", {listing.id: CountryRole.OFF, pool.id: CountryRole.SERVES}, actor
        )
        uk, oxy = await stored(sessions, listing.id), await stored(sessions, pool.id)
        assert uk is not None and (uk.config, uk.routing_config) == ({"countries": ["US", "DE"]}, {})
        assert oxy is not None and oxy.routing_config == {}

    async def test_a_refused_role_changes_no_connector(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_credential: Credential,
        pool: Connector,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        only_gb = await connector_service.create(
            project.id,
            ConnectorCreate(name="UK", credential_id=static_credential.id, config={"countries": ["GB"]}),
            actor,
        )

        with pytest.raises(InvalidConfigError, match="UK lists only GB"):
            await connector_service.set_country(
                project.id, "GB", {pool.id: CountryRole.RESERVED, only_gb.id: CountryRole.OFF}, actor
            )
        with pytest.raises(NotFoundError, match="Connector not found"):
            await connector_service.set_country(
                project.id, "GB", {pool.id: CountryRole.RESERVED, "nope": CountryRole.OFF}, actor
            )

        assert await stored(sessions, pool.id) == pool
        assert await stored(sessions, only_gb.id) == only_gb

    async def test_only_a_list_change_syncs_again(
        self,
        connector_service: ConnectorService,
        connect: Connect,
        project: Project,
        redis_client: RedisClient,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        pool = await connect(project, "US pool", OXYLABS_POOL)
        await connector_service.update(
            project.id, pool.id, ConnectorUpdate(config={**OXYLABS_POOL.connector, "country_code": ["US"]}), actor
        )
        await redis_client.client.flushdb()

        await connector_service.set_country(project.id, "US", {pool.id: CountryRole.RESERVED}, actor)
        assert await queued_job_keys(redis_client, JobKind.SYNC) == []
        assert await announced(redis_client) == [(ChangeKind.CONNECTOR, pool.id)]

        await connector_service.set_country(project.id, "DE", {pool.id: CountryRole.SERVES}, actor)
        saved = await stored(sessions, pool.id)
        assert saved is not None and saved.config["country_code"] == ["US", "DE"]
        assert await queued_job_keys(redis_client, JobKind.SYNC) == [pool.id]


class TestRemove:
    async def test_a_connector_being_deleted_takes_no_edit(
        self, connector_service: ConnectorService, project: Project, cloud: Connector, actor: Actor
    ) -> None:
        await connector_service.remove(project.id, cloud.id, actor)

        with pytest.raises(WriteRejectedError, match="being deleted"):
            await connector_service.update(project.id, cloud.id, ConnectorUpdate(enabled=True), actor)

    async def test_a_save_read_before_the_delete_leaves_it_pending_deletion(
        self,
        connector_service: ConnectorService,
        project: Project,
        cloud: Connector,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        """An edit that read the connector before the delete committed writes after it: the deletion stands."""
        await connector_service.remove(project.id, cloud.id, actor)
        async with sessions() as session:
            await ConnectorRepository(session).update(cloud.model_copy(update={"name": "Renamed"}))
            await session.commit()

        connector = await stored(sessions, cloud.id)
        assert connector is not None and (connector.name, connector.pending_deletion, connector.enabled) == (
            "Renamed",
            True,
            False,
        )

    async def test_a_connector_is_deleted_with_its_proxies_and_scale_state(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        sessions: async_sessionmaker[AsyncSession],
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        await add_proxies(sessions, static_connector, 2)
        state = AUTOSCALER_STATE_KEY.format(connector_id=static_connector.id)
        await redis_client.client.hset(state, mapping={"cooldown_until": "0"})

        await connector_service.remove(project.id, static_connector.id, actor)

        assert await stored(sessions, static_connector.id) is None
        async with sessions() as session:
            assert await ProxyRepository(session).get_by_connector(static_connector.id) == []
        assert await redis_client.client.exists(state) == 0

    async def test_a_cloud_connector_waits_for_its_instances_to_be_terminated(
        self,
        connector_service: ConnectorService,
        project: Project,
        cloud: Connector,
        sessions: async_sessionmaker[AsyncSession],
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        """The scale job terminates the instances, then deletes the connector."""
        await add_proxies(sessions, cloud, 1)
        await add_proxies(sessions, cloud, 1, ProxyStatus.DRAINING)
        await redis_client.client.flushdb()

        await connector_service.remove(project.id, cloud.id, actor)

        connector = await stored(sessions, cloud.id)
        assert connector is not None
        assert (connector.enabled, connector.pending_deletion) == (False, True)
        async with sessions() as session:
            statuses = {p.status for p in await ProxyRepository(session).get_by_connector(cloud.id)}
        assert statuses == {ProxyStatus.TERMINATING}
        assert await queued_job_keys(redis_client, JobKind.SCALE) == [cloud.id]

    async def test_the_scale_job_deletes_an_emptied_cloud_connector_with_its_scale_state(
        self,
        connector_service: ConnectorService,
        project: Project,
        cloud: Connector,
        sessions: async_sessionmaker[AsyncSession],
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        """The autoscaler hash and the instances being created go with the connector, so a later one starts clean."""
        await connector_service.remove(project.id, cloud.id, actor)
        state = AUTOSCALER_STATE_KEY.format(connector_id=cloud.id)
        creating = SCALE_CREATING_KEY.format(connector_id=cloud.id)
        await redis_client.client.hset(state, mapping={"cooldown_until": "0"})
        await redis_client.client.hset(creating, mapping={"octo-1-abcdef": '{"purpose": "scale", "at": 0}'})
        other = SCALE_CREATING_KEY.format(connector_id="other")
        await redis_client.client.hset(other, mapping={"octo-2-abcdef": '{"purpose": "scale", "at": 0}'})

        assert await connector_service.delete(cloud.id) == project.id

        assert await stored(sessions, cloud.id) is None
        assert await redis_client.client.exists(state, creating) == 0
        assert await redis_client.client.exists(other) == 1
        assert await connector_service.delete(cloud.id) is None


class TestTrafficAndErrors:
    async def test_a_traffic_reset_stores_the_point_usage_counts_from(
        self, connector_service: ConnectorService, project: Project, static_connector: Connector, actor: Actor
    ) -> None:
        saved = await connector_service.reset_traffic(project.id, static_connector.id, actor)

        assert saved.traffic_reset_at is not None
        assert saved.traffic_reset_at >= static_connector.created_at

    async def test_a_traffic_reset_asks_for_a_traffic_decision_now_and_marks_it_pending_from_then(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        """The block it lifts is the traffic job's to lift: asked for now, not at the next minute's re-check."""
        before = utc_now()
        await connector_service.reset_traffic(project.id, static_connector.id, actor)

        assert await queued_job_keys(redis_client, JobKind.TRAFFIC) == [static_connector.id]
        [(connector_id, asked)] = (await pending_marks(redis_client)).items()
        assert connector_id == static_connector.id and before <= datetime.fromisoformat(asked) <= utc_now()

    async def test_the_pending_mark_and_the_run_now_entry_go_in_one_multi(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        pipelines: Executed,
        actor: Actor,
    ) -> None:
        """Never one without the other: a mark no decision was asked for, or a decision the api never shows as awaited."""
        await connector_service.reset_traffic(project.id, static_connector.id, actor)

        # The project's alert check follows, a MULTI of its own.
        assert pipelines == [(True, ["HSET", "XADD"]), (True, ["HSET", "EXPIRE", "XADD"])]

    async def test_a_traffic_limit_edit_asks_for_a_traffic_decision_and_other_edits_do_not(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        """A raised limit lifts the block at once; a rename, or the same limit saved again, decides nothing new."""
        limited = ConnectorUpdate(traffic_config={"limit_bytes": 1000, "action": "block"})
        await connector_service.update(project.id, static_connector.id, limited, actor)
        first = await pending_marks(redis_client)
        await connector_service.update(project.id, static_connector.id, ConnectorUpdate(name="Renamed"), actor)
        await connector_service.update(project.id, static_connector.id, limited, actor)
        assert await pending_marks(redis_client) == first
        await connector_service.update(
            project.id,
            static_connector.id,
            ConnectorUpdate(traffic_config={"limit_bytes": 5000, "action": "block"}),
            actor,
        )

        assert await queued_job_keys(redis_client, JobKind.TRAFFIC) == [static_connector.id] * 2
        # Marked from the second edit on: a decision that read before it does not answer it.
        last = await pending_marks(redis_client)
        assert list(last) == [static_connector.id]
        assert datetime.fromisoformat(last[static_connector.id]) > datetime.fromisoformat(first[static_connector.id])

    @pytest.mark.parametrize(
        "change",
        [{"limit_bytes": 5000}, {"action": "interrupt"}, {"period": "week"}, {"reset_day": 3}],
        ids=["limit", "action", "period", "reset day"],
    )
    async def test_an_edit_of_what_decides_the_block_asks_for_a_traffic_decision_and_marks_it_pending(
        self,
        change: dict[str, Any],
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        await connector_service.update(project.id, static_connector.id, ConnectorUpdate(traffic_config=LIMITED), actor)
        first = await pending_marks(redis_client)

        await connector_service.update(
            project.id, static_connector.id, ConnectorUpdate(traffic_config={**LIMITED, **change}), actor
        )

        assert await queued_job_keys(redis_client, JobKind.TRAFFIC) == [static_connector.id] * 2
        last = await pending_marks(redis_client)
        assert datetime.fromisoformat(last[static_connector.id]) > datetime.fromisoformat(first[static_connector.id])

    @pytest.mark.parametrize(
        "change",
        [{"price_per_gb": 4.0}, {"currency": "GBP"}, {"warn_percent": 90}, {"limit_status": 429}],
        ids=["price", "currency", "warning line", "limit status"],
    )
    async def test_an_edit_of_what_decides_no_block_asks_for_nothing_and_marks_nothing(
        self,
        change: dict[str, Any],
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        """Usage, spend and the status clients get follow the edit at once; the stored block cannot change with it."""
        await connector_service.update(project.id, static_connector.id, ConnectorUpdate(traffic_config=LIMITED), actor)
        first = await pending_marks(redis_client)

        saved = await connector_service.update(
            project.id, static_connector.id, ConnectorUpdate(traffic_config={**LIMITED, **change}), actor
        )

        assert saved.traffic_config == {**LIMITED, **change}
        assert await queued_job_keys(redis_client, JobKind.TRAFFIC) == [static_connector.id]
        assert await pending_marks(redis_client) == first

    async def test_a_request_leaves_what_gateways_enforce_to_the_traffic_job(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        """The stored block stands, and the controller hears of nothing, until a worker's decision changes the block."""
        until = (utc_now() + timedelta(days=1)).isoformat()
        await redis_client.client.hset(TRAFFIC_BLOCKED_KEY, static_connector.id, until)

        await connector_service.reset_traffic(project.id, static_connector.id, actor)
        await connector_service.update(
            project.id,
            static_connector.id,
            ConnectorUpdate(traffic_config={"limit_bytes": 5000, "action": "block"}),
            actor,
        )

        assert await redis_client.client.hgetall(TRAFFIC_BLOCKED_KEY) == {static_connector.id: until}
        assert await runtime_entries(redis_client) == []

    async def test_errors_are_counted_in_a_row_and_cleared(
        self, connector_service: ConnectorService, cloud: Connector
    ) -> None:
        first = await connector_service.record_error(cloud.id, "quota exceeded")
        second = await connector_service.record_error(cloud.id, "still exceeded")
        assert first is not None and second is not None
        assert (second.last_error, second.consecutive_errors) == ("still exceeded", 2)
        assert second.last_error_at is not None and first.last_error_at is not None
        assert second.last_error_at >= first.last_error_at
        # An error is not an edit.
        assert second.updated_at == cloud.updated_at

        cleared = await connector_service.record_error(cloud.id, None)
        assert cleared is not None
        assert (cleared.last_error, cleared.last_error_at, cleared.consecutive_errors) == (None, None, 0)

    async def test_an_error_never_undoes_an_edit(
        self, connector_service: ConnectorService, project: Project, cloud: Connector, actor: Actor
    ) -> None:
        """One targeted UPDATE of the error columns, where today's write saved the whole cached connector."""
        await connector_service.update(project.id, cloud.id, ConnectorUpdate(name="Renamed"), actor)

        recorded = await connector_service.record_error(cloud.id, "quota exceeded")

        assert recorded is not None and recorded.name == "Renamed"

    async def test_errors_are_never_announced(
        self, connector_service: ConnectorService, cloud: Connector, redis_client: RedisClient
    ) -> None:
        """The feed carries no error field, so no compile could change: a failing vendor would recompile every retry."""
        await forget_announcements(redis_client)

        await connector_service.record_error(cloud.id, "quota exceeded")
        await connector_service.record_error(cloud.id, None)
        await connector_service.record_error(cloud.id, None)

        assert await announced(redis_client) == []

    async def test_an_error_of_a_gone_connector_is_none(self, connector_service: ConnectorService) -> None:
        assert await connector_service.record_error("nope", "quota exceeded") is None


class TestChangeEntries:
    async def test_each_admin_write_appends_one_connector_entry(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_credential: Credential,
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        await forget_announcements(redis_client)

        connector = await connector_service.create(
            project.id, ConnectorCreate(name="ISP", credential_id=static_credential.id), actor
        )
        await connector_service.update(project.id, connector.id, ConnectorUpdate(name="Renamed"), actor)
        await connector_service.reset_traffic(project.id, connector.id, actor)
        await connector_service.remove(project.id, connector.id, actor)

        assert await announced(redis_client) == [("connector", connector.id)] * 4

    async def test_a_cloud_connector_is_announced_when_marked_and_when_the_scale_job_deletes_it(
        self,
        connector_service: ConnectorService,
        project: Project,
        cloud: Connector,
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        await forget_announcements(redis_client)

        await connector_service.remove(project.id, cloud.id, actor)
        assert await connector_service.delete(cloud.id) == project.id
        # Already gone: nothing changed, nothing to announce.
        assert await connector_service.delete(cloud.id) is None

        assert await announced(redis_client) == [("connector", cloud.id)] * 2

    async def test_each_entry_follows_its_commit(
        self,
        sessions: async_sessionmaker[AsyncSession],
        jobs: JobQueue,
        redis_client: RedisClient,
        registry: ProviderRegistry,
        project: Project,
        static_credential: Credential,
        actor: Actor,
        alert_checks: AlertChecks,
    ) -> None:
        """A consumer woken by an entry reads Postgres: the write must be there by then, or it is missed."""
        witness = Witness(redis_client, lambda ref: stored(sessions, ref))
        service = ConnectorService(sessions, jobs, redis_client, registry, changes=witness, alerts=alert_checks)

        connector = await service.create(
            project.id, ConnectorCreate(name="ISP", credential_id=static_credential.id), actor
        )
        renamed = await service.update(project.id, connector.id, ConnectorUpdate(name="Renamed"), actor)
        await service.remove(project.id, connector.id, actor)

        assert witness.seen == [
            (ChangeKind.CONNECTOR, connector.id, connector),
            (ChangeKind.CONNECTOR, connector.id, renamed),
            (ChangeKind.CONNECTOR, connector.id, None),
        ]

    async def test_a_refused_write_announces_nothing(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        redis_client: RedisClient,
        actor: Actor,
    ) -> None:
        await forget_announcements(redis_client)

        with pytest.raises(InvalidConfigError):
            await connector_service.update(
                project.id, static_connector.id, ConnectorUpdate(traffic_config={"limit_status": 200}), actor
            )
        with pytest.raises(NameConflictError):
            await connector_service.create(
                project.id, ConnectorCreate(name="isp", credential_id=static_connector.credential_id), actor
            )
        with pytest.raises(NotFoundError):
            await connector_service.remove(project.id, "nope", actor)

        assert await announced(redis_client) == []


class TestAuditLog:
    async def test_a_create_records_each_setting_one_key_down_with_the_types_secret_masked(
        self,
        connector_service: ConnectorService,
        project: Project,
        bright_data: Credential,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        connector = await connector_service.create(
            project.id,
            ConnectorCreate(name="Bright", credential_id=bright_data.id, config=ZONE, routing_config={"weight": 3}),
            actor,
        )

        [entry] = await audit_entries(sessions, connector.id)
        assert (entry.action, entry.entity_type, entry.entity_name, entry.project_id, entry.actor) == (
            "created",
            "connector",
            "Bright",
            project.id,
            ACTOR_NAME,
        )
        assert (entry.changes["config.zone_password"], entry.changes["config.zone_name"]) == (
            [None, MASK],
            [None, "residential_1"],
        )
        assert (entry.changes["routing_config.weight"], entry.changes["credential_id"]) == ([None, 3], [None, bright_data.id])
        # What its state, its credential's type and the counts say is never a person's edit.
        assert not entry.changes.keys() & {"project_id", "credential_type", "pending_deletion", "proxy_count"}

    async def test_an_edit_records_what_it_changed_and_one_that_changes_nothing_records_nothing(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        edit = ConnectorUpdate(name="Renamed", routing_config={"weight": 3})
        await connector_service.update(project.id, static_connector.id, edit, actor)
        await connector_service.update(project.id, static_connector.id, edit, actor)

        created, *edited = await audit_entries(sessions, static_connector.id)
        assert created.action == "created"
        assert [(e.action, e.entity_name, e.changes) for e in edited] == [
            ("updated", "Renamed", {"name": ["ISP", "Renamed"], "routing_config.weight": [None, 3]}),
        ]

    async def test_a_secret_config_key_is_recorded_as_set_changed_or_cleared_and_never_stored(
        self,
        connector_service: ConnectorService,
        project: Project,
        bright_data: Credential,
        static_credential: Credential,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        connector = await connector_service.create(
            project.id, ConnectorCreate(name="Bright", credential_id=bright_data.id, config=ZONE), actor
        )
        changed = ConnectorUpdate(config={**ZONE, "zone_password": "zone-secret-2"})
        await connector_service.update(project.id, connector.id, changed, actor)
        # Moved to a type whose config has no such key: the old type's secret is still masked as it goes.
        moved = ConnectorUpdate(credential_id=static_credential.id, config={})
        await connector_service.update(project.id, connector.id, moved, actor)

        assert [e.changes.get("config.zone_password") for e in await audit_entries(sessions, connector.id)] == [
            [None, MASK],
            [MASK, MASK],
            [MASK, None],
        ]
        stored = await audit_text(sessions)
        assert "zone-secret-1" not in stored and "zone-secret-2" not in stored

    async def test_a_type_no_longer_registered_masks_its_whole_config(
        self,
        connector_service: ConnectorService,
        registry: ProviderRegistry,
        project: Project,
        bright_data: Credential,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        """A custom provider disabled since: which of its keys were secret is no longer known."""
        connector = await connector_service.create(
            project.id, ConnectorCreate(name="Bright", credential_id=bright_data.id, config=ZONE), actor
        )
        registry.unregister("brightdata")

        await connector_service.remove(project.id, connector.id, actor)

        deleted = (await audit_entries(sessions, connector.id))[-1]
        assert deleted.action == "deleted"
        assert {key: value for key, value in deleted.changes.items() if key.startswith("config.")} == {
            "config.zone_name": [MASK, None],
            "config.zone_password": [MASK, None],
            "config.proxy_type": [MASK, None],
            "config.session_mode": [MASK, None],
            "config.num_proxies": [MASK, None],
        }

    async def test_a_country_set_across_connectors_records_one_entry_per_connector_it_changed(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_credential: Credential,
        static_connector: Connector,
        pool: Connector,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        listing = await connector_service.create(
            project.id,
            ConnectorCreate(name="UK", credential_id=static_credential.id, config={"countries": ["GB", "US"]}),
            actor,
        )
        roles = {listing.id: CountryRole.RESERVED, pool.id: CountryRole.OFF, static_connector.id: CountryRole.SERVES}

        await connector_service.set_country(project.id, "GB", roles, actor)

        # The static connector lists none and serves it already: unchanged, so no entry.
        edits = [e for e in await audit_entries(sessions) if e.action == "updated"]
        assert {e.entity_id: (e.changes, e.details) for e in edits} == {
            listing.id: ({"routing_config.reserved_countries": [None, ["GB"]]}, {"country": "GB"}),
            pool.id: ({"routing_config.excluded_countries": [None, ["GB"]]}, {"country": "GB"}),
        }

    async def test_a_traffic_reset_is_recorded_as_its_own_action(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        saved = await connector_service.reset_traffic(project.id, static_connector.id, actor)

        entry = (await audit_entries(sessions, static_connector.id))[-1]
        assert (entry.action, list(entry.changes)) == ("traffic_reset", ["traffic_reset_at"])
        before, after = entry.changes["traffic_reset_at"]
        assert before is None and datetime.fromisoformat(after) == saved.traffic_reset_at

    async def test_a_delete_is_recorded_once_and_the_scale_jobs_delete_never(
        self,
        connector_service: ConnectorService,
        project: Project,
        static_connector: Connector,
        cloud: Connector,
        sessions: async_sessionmaker[AsyncSession],
        actor: Actor,
    ) -> None:
        await connector_service.remove(project.id, static_connector.id, actor)
        await connector_service.remove(project.id, cloud.id, actor)
        # Waiting for its instances, asked again: it marks nothing new.
        await connector_service.remove(project.id, cloud.id, actor)
        # Emptied, the scale job deletes it: a system write.
        assert await connector_service.delete(cloud.id) == project.id

        deleted = [e for e in await audit_entries(sessions) if e.action == "deleted"]
        assert [(e.entity_id, e.entity_name, e.changes["name"]) for e in deleted] == [
            (static_connector.id, "ISP", ["ISP", None]),
            (cloud.id, "AWS", ["AWS", None]),
        ]
        # As the cloud connector stood when the delete marked it: enabled.
        assert deleted[1].changes["enabled"] == [True, None]

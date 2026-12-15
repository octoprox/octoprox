# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Connector writes: create, edit, delete, traffic reset and error recording, and the work each starts.

Each write but an error's is announced after its commit, and the runs it needs are asked for after that, its project's
alert check among them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Literal

import structlog
from sqlalchemy.exc import IntegrityError

from api.core import utc_now
from api.core.logging import error_text
from api.core.roles import JobKind
from api.db.redis import (
    AUTOSCALER_STATE_KEY,
    QUARANTINE_KEY,
    SCALE_CREATING_KEY,
    TRAFFIC_PENDING_KEY,
)
from api.db.repository import (
    ConnectorRepository,
    CredentialRepository,
    ProjectRepository,
    ProxyRepository,
)
from api.db.streams import ChangeKind, RuntimeSignal
from api.models.audit import AuditAction
from api.models.connector import (
    Connector,
    ConnectorAdjustment,
    ConnectorCreate,
    ConnectorUpdate,
    RateLimitConfig,
    validate_health_check_config,
    validate_rate_limit_config,
    validate_routing_config,
    validate_traffic_config,
)
from api.models.countries import CountryRole
from api.models.location import normalize_country_code, normalize_country_list
from api.services.errors import (
    InvalidConfigError,
    NameConflictError,
    NotFoundError,
    WriteRejectedError,
    name_conflict,
    validated,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from api.attention.requests import AlertChecks
    from api.core.audit import Actor
    from api.db.redis import RedisClient
    from api.db.session import SessionFactory
    from api.db.streams import ChangeLog
    from api.jobs.queue import JobQueue
    from api.models.credential import Credential
    from api.providers.registry import ProviderRegistry
    from api.providers.sdk.descriptor import UdpRelay

logger = structlog.get_logger()

# The per-project unique index on connector names (migration 022; case-insensitive).
_NAME_UNIQUE = "ix_connectors_project_name_unique"
# The Redis keys a connector's scaling keeps, by connector ID: its autoscaler state and its instances being created.
_SCALE_KEYS = (AUTOSCALER_STATE_KEY, SCALE_CREATING_KEY)


class ConnectorService:
    """Creates, edits and deletes connectors, resets their traffic and records their errors.

    Args:
        redis_client: Lifts quarantines, marks connectors pending a traffic decision and deletes a deleted connector's keys; its request deadline bounds those steps.
        alerts: Asks for the project's alert check after each write, so a fix clears its line within seconds.
    """

    def __init__(
        self,
        session_factory: SessionFactory,
        jobs: JobQueue,
        redis_client: RedisClient,
        provider_registry: ProviderRegistry,
        *,
        changes: ChangeLog,
        alerts: AlertChecks,
    ) -> None:
        self._session_factory = session_factory
        self._jobs = jobs
        self._redis = redis_client
        self._registry = provider_registry
        self._changes = changes
        self._alerts = alerts

    async def create(self, project_id: str, data: ConnectorCreate, actor: Actor) -> Connector:
        """Validate and store a new connector of the project; the saved connector.

        A project being deleted takes none, since its deletion removes only the connectors it found.
        """
        async with self._session_factory() as session:
            project = await ProjectRepository(session).get_by_id(project_id, for_share=True)
            if project is None:
                raise NotFoundError("Project not found")
            if project.pending_deletion:
                raise WriteRejectedError("The project is being deleted")
            credential = await self._credential_of(session, data.credential_id, project_id)
            connector = Connector(
                name=data.name,
                credential_id=credential.id,
                credential_type=credential.type,
                project_id=project_id,
                config=self._provider_config(credential, data.config),
                routing_config=_given(validate_routing_config, data.routing_config),
                rate_limit_config=_given(validate_rate_limit_config, data.rate_limit_config),
                traffic_config=_given(validate_traffic_config, data.traffic_config),
                health_check_config=_given(validate_health_check_config, data.health_check_config),
                udp_enabled=data.udp_enabled,
                enabled=data.enabled,
            )
            self._check_countries(connector, credential)
            self._check_udp(connector, credential)
            try:
                await ConnectorRepository(session).create(connector)
                masked = self._registry.audit_masked("connector", connector.credential_type)
                await actor.created(session, connector, masked=masked)
                await session.commit()
            except IntegrityError as exc:
                raise _taken(exc, connector.name) from None
        logger.info("Added connector", connector_id=connector.id, name=connector.name)
        await self._changes.record(ChangeKind.CONNECTOR, connector.id)
        await self._start_work(connector)
        await self._alerts.request(project_id)
        return connector

    async def update(self, project_id: str, connector_id: str, data: ConnectorUpdate, actor: Actor) -> Connector:
        """Apply the fields ``data`` sets to a connector of the project; the saved connector.

        A new provider config is validated for the connector's credential
        type, the new credential's when the edit also moves it to another
        credential of the project. A connector being deleted takes no edit.
        """
        async with self._session_factory() as session:
            current, credential = await self._editable(session, project_id, connector_id)
            changes: dict[str, Any] = {}
            if data.name is not None:
                changes["name"] = data.name
            if data.credential_id is not None:
                credential = await self._credential_of(session, data.credential_id, current.project_id)
                changes |= {"credential_id": credential.id, "credential_type": credential.type}
            if data.config is not None:
                changes["config"] = self._provider_config(credential, data.config) if credential else data.config
            if data.routing_config is not None:
                changes["routing_config"] = validated(validate_routing_config, data.routing_config)
            if data.rate_limit_config is not None:
                changes["rate_limit_config"] = validated(validate_rate_limit_config, data.rate_limit_config)
            if data.traffic_config is not None:
                changes["traffic_config"] = validated(validate_traffic_config, data.traffic_config)
            if data.health_check_config is not None:
                changes["health_check_config"] = validated(validate_health_check_config, data.health_check_config)
            if data.udp_enabled is not None:
                changes["udp_enabled"] = data.udp_enabled
            if data.enabled is not None:
                changes["enabled"] = data.enabled
            return await self._apply(session, current, credential, changes, actor)

    async def adjust(
        self,
        project_id: str,
        connector_id: str,
        actor: Actor,
        *,
        enabled: bool | None = None,
        weight: int | None = None,
        max_proxies: int | None = None,
        countries: list[str] | None = None,
        rate_limit: dict[str, Any] | Literal["off"] | None = None,
        health_check_interval: int | Literal["default"] | None = None,
        traffic: dict[str, Any] | None = None,
        udp_enabled: bool | None = None,
    ) -> ConnectorAdjustment:
        """Set the settings given on a connector of the project, as an edit does; those left None stay as they are.

        ``max_proxies`` and ``countries`` go to the provider config keys the connector's type keeps them under. A
        ``rate_limit`` and ``traffic`` are merged into the ones it has, ``"off"`` removing the rate limit; a
        ``health_check_interval`` of ``"default"`` leaves the interval to the install; ``udp_enabled`` turns HTTP/3
        (UDP) on or off. Nothing is written, recorded or asked for when none would change; a
        connector being deleted takes none.
        """
        async with self._session_factory() as session:
            current, credential = await self._editable(session, project_id, connector_id)
            size_key = self._registry.size_key(current.credential_type)
            country_key = self._registry.country_list_key(current.credential_type)
            settings = {
                "enabled": current.enabled if enabled is None else enabled,
                "config": self._provider_settings(
                    current, credential, size_key, max_proxies, country_key, countries
                ),
                "routing_config": current.routing_config
                if weight is None
                else validated(validate_routing_config, {**current.routing_config, "weight": weight}),
                "rate_limit_config": _rate_limit(current, rate_limit),
                "health_check_config": _health_check(current, health_check_interval),
                "traffic_config": current.traffic_config
                if traffic is None
                else validated(validate_traffic_config, {**current.traffic_config, **traffic}),
                "udp_enabled": current.udp_enabled if udp_enabled is None else udp_enabled,
            }
            changes = {key: value for key, value in settings.items() if value != getattr(current, key)}
            after = await self._apply(session, current, credential, changes, actor) if changes else current
        return ConnectorAdjustment(
            current,
            after,
            self._registry.is_cloud(current.credential_type),
            size_key,
            country_key,
            self._udp_relay(after, credential),
        )

    async def set_country(
        self, project_id: str, country: str, roles: Mapping[str, CountryRole], actor: Actor
    ) -> None:
        """Set how each connector named in ``roles`` stands to ``country``, all in one transaction or none.

        ``country`` is normalized first (``uk`` is ``GB``), after the project is found. A connector listing countries
        gets the country on or off its list, which provisions or drops its slots; one listing none gets it excluded or
        not. Either reserves it or not.
        """
        edited: list[tuple[Connector, Connector]] = []
        async with self._session_factory() as session:
            if await ProjectRepository(session).get_by_id(project_id) is None:
                raise NotFoundError("Project not found")
            try:
                code = normalize_country_code(country)
            except ValueError as exc:
                raise InvalidConfigError(str(exc)) from None
            if code is None:
                raise InvalidConfigError("A country code is required")
            connectors = ConnectorRepository(session)
            credentials = CredentialRepository(session)
            for connector_id, role in roles.items():
                current = await connectors.get_in_project(project_id, connector_id)
                if current is None:
                    raise NotFoundError("Connector not found")
                credential = await credentials.get_by_id(current.credential_id)
                changed = self._with_country_role(current, credential, code, role)
                if changed.config == current.config and changed.routing_config == current.routing_config:
                    continue
                self._check_countries(changed, credential)
                saved = await self._save(session, changed)
                masked = self._registry.audit_masked("connector", current.credential_type)
                await actor.updated(session, current, saved, masked=masked, details={"country": code})
                edited.append((current, saved))
            await session.commit()
        for current, saved in edited:
            logger.info("Updated connector", connector_id=saved.id, name=saved.name, country=code)
            await self._changes.record(ChangeKind.CONNECTOR, saved.id)
            if saved.config != current.config:
                await self._start_work(saved)
        if edited:
            await self._alerts.request(project_id)

    async def remove(self, project_id: str, connector_id: str, actor: Actor) -> None:
        """Delete a connector of the project, as the api's delete does: any but a cloud connector goes now.

        A cloud connector's instances are the scale job's to terminate first: its proxies are marked terminating, it is
        disabled and marked ``pending_deletion``, and a scale run is asked for.
        """
        proxy_ids: list[str] = []
        async with self._session_factory() as session:
            connectors = ConnectorRepository(session)
            connector = await connectors.get_in_project(project_id, connector_id)
            if connector is None:
                raise NotFoundError("Connector not found")
            cloud = self._registry.is_cloud(connector.credential_type)
            if cloud:
                proxy_ids = await ProxyRepository(session).mark_terminating(connector_id)
                removed = await connectors.mark_pending_deletion(connector_id)
            else:
                removed = await connectors.delete(connector_id) is not None
            if removed:
                masked = self._registry.audit_masked("connector", connector.credential_type)
                await actor.deleted(session, connector, masked=masked)
            await session.commit()
        await self._changes.record(ChangeKind.CONNECTOR, connector_id)
        await self._alerts.request(project_id)
        if not cloud:
            await self._removed(connector_id)
            return
        logger.info("Marked cloud connector for deletion", connector_id=connector_id, proxy_count=len(proxy_ids))
        await self._jobs.request_now(JobKind.SCALE, [connector_id])

    async def delete(self, connector_id: str) -> str | None:
        """Delete a connector now, with its proxies and history by cascade; the project it was in as it went, or None
        when it was gone already.

        The scale job calls this for a cloud connector pending deletion once
        its last instance is terminated.
        """
        async with self._session_factory() as session:
            project_id = await ConnectorRepository(session).delete(connector_id)
            await session.commit()
        if project_id is not None:
            await self._changes.record(ChangeKind.CONNECTOR, connector_id)
            await self._removed(connector_id)
        return project_id

    async def forget(self, connector_id: str) -> None:
        """Delete the Redis keys a gone connector leaves: its autoscaler state and its instances being created.

        Raises when Redis does not take the delete.
        """
        await self._redis.client.delete(*(key.format(connector_id=connector_id) for key in _SCALE_KEYS))

    async def reset_traffic(self, project_id: str, connector_id: str, actor: Actor) -> Connector:
        """Start the connector's traffic usage over from now, for a vendor top-up or a plan change; the saved connector.

        History is untouched: the current period counts from this moment, and a traffic decision is asked for now.
        """
        async with self._session_factory() as session:
            connector = await ConnectorRepository(session).get_in_project(project_id, connector_id)
            if connector is None:
                raise NotFoundError("Connector not found")
            saved = await self._save(session, connector.model_copy(update={"traffic_reset_at": utc_now()}))
            await actor.updated(
                session,
                connector,
                saved,
                masked=self._registry.audit_masked("connector", connector.credential_type),
                action=AuditAction.TRAFFIC_RESET,
            )
            await session.commit()
        logger.info("Connector traffic usage reset", connector_id=connector_id, name=saved.name)
        await self._changes.record(ChangeKind.CONNECTOR, connector_id)
        # The block the reset lifts is the traffic job's to lift; its decision asks for the alert check that clears the
        # line, and this one clears the near-limit line at once.
        await self._ask_for_traffic_decision(connector_id)
        await self._alerts.request(project_id)
        return saved

    async def record_error(self, connector_id: str, error: str | None) -> Connector | None:
        """Record a cloud error (``consecutive_errors`` counts up), or clear it with None; the connector, if any.

        The scale job's backoff reads the error fields from the connector this returns; no change entry, since the
        feed compile clears these fields and no feed can change.
        """
        async with self._session_factory() as session:
            written = await ConnectorRepository(session).record_error(connector_id, error)
            connector = await ConnectorRepository(session).get_by_id(connector_id)
            await session.commit()
        if connector is not None and written:
            if error is None:
                logger.info("Connector error cleared", connector_id=connector_id)
            else:
                logger.warning(
                    "Connector error recorded",
                    connector_id=connector_id,
                    error=error,
                    consecutive_errors=connector.consecutive_errors,
                )
        return connector

    @staticmethod
    async def _editable(session: AsyncSession, project_id: str, connector_id: str) -> tuple[Connector, Credential | None]:
        """A connector of the project an edit may change, with its credential; one being deleted takes no edit."""
        current = await ConnectorRepository(session).get_in_project(project_id, connector_id)
        if current is None:
            raise NotFoundError("Connector not found")
        if current.pending_deletion:
            raise WriteRejectedError("The connector is being deleted")
        return current, await CredentialRepository(session).get_by_id(current.credential_id)

    async def _apply(
        self,
        session: AsyncSession,
        current: Connector,
        credential: Credential | None,
        changes: dict[str, Any],
        actor: Actor,
    ) -> Connector:
        """Store ``changes`` to ``current`` with its History entry and commit, then announce it and ask for the runs
        it needs; the saved connector."""
        connector_id = current.id
        edited = current.model_copy(update=changes)
        if changes.keys() & {"config", "routing_config", "credential_id"}:
            # Only an edit of what the check reads, so a connector stored unreadable can still be disabled or renamed.
            self._check_countries(edited, credential)
        if changes.get("udp_enabled") and not current.udp_enabled:
            # Only an edit turning HTTP/3 on: a switch left on (given again or not) without a relay carries no UDP, so
            # other edits pass.
            self._check_udp(edited, credential)
        # Proxies quarantined under the old rate limit are released (read now, lifted after the commit).
        lifted = (
            [proxy.id for proxy in await ProxyRepository(session).get_by_connector(connector_id)]
            if edited.rate_limit_config != current.rate_limit_config
            else []
        )
        try:
            saved = await self._save(session, edited)
            masked = self._registry.audit_masked("connector", current.credential_type, saved.credential_type)
            await actor.updated(session, current, saved, masked=masked)
            await session.commit()
        except IntegrityError as exc:
            raise _taken(exc, edited.name) from None
        logger.info("Updated connector", connector_id=connector_id, name=saved.name)
        await self._changes.record(ChangeKind.CONNECTOR, connector_id)
        if lifted:
            await self._redis.after_commit(
                lambda: self._lift(lifted), "lift the connector's quarantines", connector_id=connector_id
            )
        await self._start_work(saved)
        if not saved.parsed_traffic_config.blocks_alike(current.parsed_traffic_config):
            # Decided again now, so a raised limit lifts a block at once rather than at the next minute's re-check.
            await self._ask_for_traffic_decision(connector_id)
        await self._alerts.request(current.project_id)
        return saved

    @staticmethod
    async def _credential_of(session: AsyncSession, credential_id: str, project_id: str) -> Credential:
        """The credential a connector is to use: it must exist and belong to the connector's project."""
        credential = await CredentialRepository(session).get_by_id(credential_id)
        if credential is None:
            raise NotFoundError("Credential not found")
        if credential.project_id != project_id:
            raise WriteRejectedError("Credential does not belong to this project")
        return credential

    def _with_country_role(
        self, connector: Connector, credential: Credential | None, country: str, role: CountryRole
    ) -> Connector:
        """``connector`` with ``country`` in the role asked: listed or not when it lists any, else excluded or not."""
        routing = validated(validate_routing_config, connector.routing_config)
        reserved = [code for code in routing.get("reserved_countries", []) if code != country]
        excluded = [code for code in routing.get("excluded_countries", []) if code != country]
        if role is CountryRole.RESERVED:
            reserved.append(country)
        config = connector.config
        declared = self._declared(connector, credential)
        listed = country in declared
        if not declared:
            if role is CountryRole.OFF:
                excluded.append(country)
        elif listed == (role is CountryRole.OFF):
            key = self._registry.country_list_key(connector.credential_type)
            if key is None:
                raise InvalidConfigError(f"The countries of {connector.name} cannot be edited")
            if listed and declared == [country]:
                raise InvalidConfigError(
                    f"{connector.name} lists only {country}; taking it off would make it serve every country, "
                    "so edit or disable the connector instead"
                )
            countries = [code for code in declared if code != country] if listed else [*declared, country]
            config = {**config, key: countries}
            if credential is not None:
                config = self._provider_config(credential, config)
        routing_config = validated(
            validate_routing_config,
            {**routing, "reserved_countries": reserved, "excluded_countries": excluded},
        )
        return connector.model_copy(update={"config": config, "routing_config": routing_config})

    def _check_countries(self, connector: Connector, credential: Credential | None) -> None:
        """Refuse reservations and exclusions that do not fit the countries the connector lists."""
        try:
            routing = connector.parsed_routing_config
            if routing.reserved_countries or routing.excluded_countries:
                routing.check_countries(self._declared(connector, credential))
        except ValueError as exc:
            raise InvalidConfigError(str(exc)) from None

    def _check_udp(self, connector: Connector, credential: Credential | None) -> None:
        """Refuse HTTP/3 (UDP) on a connector that cannot relay UDP: only a proxy type whose provider YAML declares a
        UDP relay can, with a port that renders to one from the connector's settings."""
        if not connector.udp_enabled:
            return
        reason = self._without_udp(connector, credential)
        if reason is not None:
            raise InvalidConfigError(
                f"{connector.name} cannot take HTTP/3 (UDP): {reason}. "
                "Only vendor connectors with sessions whose provider YAML declares a UDP relay (udp) can."
            )
        try:
            provider = self._registry.descriptor_provider(connector, credential)
            if provider is not None:
                provider.udp_relay()
        except ValueError as exc:
            raise InvalidConfigError(f"{connector.name} cannot take HTTP/3 (UDP): {error_text(exc)}.") from None

    def _udp_relay(self, connector: Connector, credential: Credential | None) -> UdpRelay | None:
        """The UDP relay the connector's proxy type of sessions declares, rendered for it; None when it declares none or
        it does not render."""
        if self._without_udp(connector, credential) is not None:
            return None
        try:
            provider = self._registry.descriptor_provider(connector, credential)
            return provider.udp_relay() if provider is not None else None
        except ValueError:
            return None

    def _without_udp(self, connector: Connector, credential: Credential | None) -> str | None:
        """Why the connector cannot relay UDP; None for a proxy type of sessions whose provider YAML declares a relay."""
        ptype = self._registry.get(connector.credential_type)
        if ptype is None:
            return "its provider type is not installed"
        if ptype.cloud:
            return "its cloud instances run Squid, which relays no UDP"
        if ptype.descriptor is None:
            return "it is a static connector"
        try:
            spec = ptype.descriptor.resolve_proxy_type(credential.config if credential else {}, connector.config)
        except ValueError as exc:
            return f"its proxy type could not be read ({error_text(exc)})"
        if spec.mode == "port":
            return "each port of its proxy type is its own exit, so one UDP port would reach another"
        if spec.mode == "list":
            return "its proxies come from the vendor's list, each its own endpoint"
        if spec.udp is None:
            return "its provider's YAML declares no UDP relay for its proxy type"
        return None

    def _declared(self, connector: Connector, credential: Credential | None) -> list[str]:
        """The countries the connector lists, as routing reads them."""
        try:
            return self._registry.declared_countries(connector, credential)
        except Exception as exc:
            raise InvalidConfigError(f"The countries of {connector.name} could not be read: {error_text(exc)}") from None

    def _provider_settings(
        self,
        current: Connector,
        credential: Credential | None,
        size_key: str | None,
        max_proxies: int | None,
        country_key: str | None,
        countries: list[str] | None,
    ) -> dict[str, Any]:
        """The connector's provider config with Maximum proxies and the countries set under their keys where given;
        the stored config when neither would change it."""
        wanted: dict[str, Any] = {}
        unchanged = True
        if max_proxies is not None:
            if size_key is None:
                raise InvalidConfigError(f"{current.name} has no Maximum proxies to set")
            wanted[size_key] = max_proxies
            unchanged = current.config.get(size_key) == max_proxies
        if countries is not None:
            if country_key is None:
                raise InvalidConfigError(f"{current.name} lists no countries to set")
            try:
                wanted[country_key] = normalize_country_list(countries)
            except ValueError as exc:
                raise InvalidConfigError(str(exc)) from None
            unchanged = unchanged and current.countries_under(country_key) == wanted[country_key]
        if unchanged:
            return current.config
        config = {**current.config, **wanted}
        return self._provider_config(credential, config) if credential else config

    def _provider_config(self, credential: Credential, config: dict[str, Any]) -> dict[str, Any]:
        """``config`` validated for the provider type of ``credential``."""
        return validated(
            lambda raw: self._registry.validate_connector_config(credential.type, raw, credential.config), config
        )

    async def _save(self, session: AsyncSession, connector: Connector) -> Connector:
        """Write ``connector``'s definition; the connector as stored, ``updated_at`` stamped."""
        saved = await ConnectorRepository(session).update(connector)
        if saved is None:
            # Deleted between the read and the write.
            raise NotFoundError("Connector not found")
        return saved

    async def _start_work(self, connector: Connector) -> None:
        """Ask for the runs a created or edited connector needs now: a sync, a scale."""
        if self._registry.is_syncable(connector.credential_type):
            await self._jobs.request_now(JobKind.SYNC, [connector.id])
        if self._registry.is_cloud(connector.credential_type):
            await self._jobs.request_now(JobKind.SCALE, [connector.id])

    async def _lift(self, proxy_ids: list[str]) -> None:
        """End the quarantines of ``proxy_ids`` and announce it on the runtime stream, in one MULTI."""
        pipe = self._redis.client.pipeline(transaction=True)
        pipe.zrem(QUARANTINE_KEY, *proxy_ids)
        RuntimeSignal.QUARANTINE.append(pipe, *proxy_ids)
        await pipe.execute()

    async def _ask_for_traffic_decision(self, connector_id: str) -> None:
        """Ask a worker for the connector's traffic decision now, and mark the connector pending until a decision is stored.

        A request Redis refuses is logged, the write standing.
        """
        await self._redis.after_commit(
            lambda: self._send_traffic_request(connector_id), "ask for a traffic decision", connector_id=connector_id
        )

    async def _send_traffic_request(self, connector_id: str) -> None:
        """Mark the connector pending with the request's time, and append its ``traffic`` run-now entry, in one MULTI."""
        pipe = self._redis.client.pipeline(transaction=True)
        pipe.hset(TRAFFIC_PENDING_KEY, connector_id, utc_now().isoformat())
        self._jobs.append(pipe, JobKind.TRAFFIC, connector_id)
        await pipe.execute()

    async def _removed(self, connector_id: str) -> None:
        """Log a connector this service deleted, then forget its keys; a delete Redis refuses is logged, the write standing."""
        logger.info("Removed connector", connector_id=connector_id)
        await self._redis.after_commit(
            lambda: self.forget(connector_id), "delete the connector's scale state", connector_id=connector_id
        )


def _rate_limit(current: Connector, rate_limit: dict[str, Any] | Literal["off"] | None) -> dict[str, Any]:
    """The rate limit config an adjustment leaves: the stored one, none for ``"off"``, or the given keys merged in."""
    if rate_limit is None:
        return current.rate_limit_config
    if rate_limit == "off":
        return {}
    merged = {**current.rate_limit_config, **rate_limit}
    missing = [name for name, spec in RateLimitConfig.model_fields.items() if spec.is_required() and name not in merged]
    if missing:
        raise InvalidConfigError(f"{current.name} has no rate limit yet; give {', '.join(missing)} too")
    return validated(validate_rate_limit_config, merged)


def _health_check(current: Connector, interval: int | Literal["default"] | None) -> dict[str, Any]:
    """The health check config an adjustment leaves: the stored one, the install's interval for ``"default"``, or the
    given one."""
    if interval is None:
        return current.health_check_config
    seconds = None if interval == "default" else interval
    return validated(validate_health_check_config, {**current.health_check_config, "interval_seconds": seconds})


def _given(validate: Callable[[dict[str, Any]], dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    """A JSON config of a new connector, validated; one left empty is stored empty."""
    return validated(validate, config) if config else {}


def _taken(exc: IntegrityError, name: str) -> NameConflictError:
    """The per-project unique name ``name`` collided with."""
    return name_conflict(exc, {_NAME_UNIQUE: f"A connector named '{name}' already exists in this project"})

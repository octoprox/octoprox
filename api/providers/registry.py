# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The provider registry: one lookup table for every provider type a credential can name, whatever its origin.

Each process builds one at start (:func:`registry_from_settings`) and hands it to whatever needs providers.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import structlog

from api.models.cloud_options import COUNTRIES
from api.models.connector import Connector
from api.models.credential import Credential
from api.providers.base import SyncableProvider
from api.providers.code_types import code_provider_definitions, code_validators
from api.providers.sdk.descriptor import FieldScope, FieldSpec, OptionSpec, ProviderDescriptor
from api.providers.sdk.egress import EgressPolicy
from api.providers.sdk.loader import (
    load_builtin_descriptors,
    load_directory,
    load_entry_points,
)
from api.providers.sdk.provider import DescriptorProvider, SdkRuntime
from api.providers.sdk.validation import FieldSetValidator

if TYPE_CHECKING:
    from api.core.config import Settings

logger = structlog.get_logger()

ProviderKind = Literal["code", "descriptor"]
ProviderSource = Literal["builtin", "file", "plugin", "custom"]
ProviderFactory = Callable[[Connector, Credential], SyncableProvider]
CredentialValidatorFn = Callable[[dict[str, Any]], dict[str, Any]]
ConnectorValidatorFn = Callable[[dict[str, Any], dict[str, Any] | None], dict[str, Any]]


class UnknownProviderError(ValueError):
    """The credential type has no registered provider."""


@dataclass
class ProviderType:
    """Everything the application needs to know about one provider type."""

    id: str
    name: str
    description: str
    kind: ProviderKind
    source: ProviderSource
    credential_fields: list[FieldSpec]
    connector_fields: list[FieldSpec]
    credential_validator: CredentialValidatorFn
    connector_validator: ConnectorValidatorFn
    syncable: bool = False
    cloud: bool = False
    descriptor: ProviderDescriptor | None = None
    factory: ProviderFactory | None = None
    origin: str = ""
    logo: str | None = None
    logo_dark: str | None = None
    docs_url: str | None = None
    beta: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def editable(self) -> bool:
        return self.source == "custom"

    def egress_hosts(self) -> list[str]:
        return self.descriptor.egress_hosts() if self.descriptor else []

    def gateway_hosts(self) -> list[str]:
        return self.descriptor.gateway_hosts() if self.descriptor else []

    def discovery_hosts(self) -> list[str]:
        return self.descriptor.discovery_hosts() if self.descriptor else []

    @property
    def size_key(self) -> str | None:
        """The connector field its connectors keep Maximum proxies under: ``max_proxies`` on a cloud type, the count
        field of a descriptor's proxy types otherwise; None when its connectors have none."""
        keys = {spec.key for spec in self.connector_fields}
        if self.cloud:
            candidates = ["max_proxies"]
        elif self.descriptor is not None:
            candidates = [
                ptype.count_field.removeprefix("connector.")
                for ptype in self.descriptor.proxy_types
                if ptype.count_field.startswith("connector.")
            ]
        else:
            candidates = []
        return next((key for key in candidates if key in keys), None)


def countries_preset() -> list[OptionSpec]:
    return [OptionSpec(value=c.code, label=c.name) for c in COUNTRIES]


class ProviderRegistry:
    """Mutable, process-local registry of provider types."""

    def __init__(self, runtime: SdkRuntime | None = None) -> None:
        self._types: dict[str, ProviderType] = {}
        self._runtime = runtime or SdkRuntime()
        self._presets: dict[str, list[OptionSpec]] = {"countries": countries_preset()}

    # --- runtime --------------------------------------------------------------------

    @property
    def runtime(self) -> SdkRuntime:
        return self._runtime

    @property
    def presets(self) -> dict[str, list[OptionSpec]]:
        return self._presets

    # --- registration -------------------------------------------------------------

    def register(self, ptype: ProviderType) -> ProviderType:
        existing = self._types.get(ptype.id)
        if existing is not None and existing.source != ptype.source:
            raise ValueError(
                f"provider id '{ptype.id}' is already taken by a {existing.source} provider"
            )
        self._types[ptype.id] = ptype
        logger.debug("Registered provider type", provider_id=ptype.id, source=ptype.source, kind=ptype.kind)
        return ptype

    def unregister(self, type_id: str) -> bool:
        return self._types.pop(type_id, None) is not None

    def register_code_type(
        self,
        *,
        type_id: str,
        name: str,
        description: str,
        credential_fields: list[FieldSpec],
        connector_fields: list[FieldSpec],
        cloud: bool,
    ) -> ProviderType:
        credential_validator, connector_validator = code_validators(type_id)
        return self.register(
            ProviderType(
                id=type_id,
                name=name,
                description=description,
                kind="code",
                source="builtin",
                credential_fields=credential_fields,
                connector_fields=connector_fields,
                credential_validator=credential_validator,
                connector_validator=connector_validator,
                syncable=False,
                cloud=cloud,
                origin="code",
            )
        )

    def register_descriptor(
        self,
        descriptor: ProviderDescriptor,
        source: ProviderSource,
        origin: str = "",
        provider_class: type[Any] | None = None,
    ) -> ProviderType:
        """Register a descriptor-driven provider (optionally backed by a plugin class)."""
        capture_keys = set(descriptor.validation.capture) if descriptor.validation else set()
        credential_validator = FieldSetValidator(
            descriptor.credential_fields, "credential", presets=self._presets, extra_allowed=capture_keys
        )
        connector_validator = FieldSetValidator(
            descriptor.connector_fields, "connector", presets=self._presets
        )
        runtime = self._runtime

        def factory(connector: Connector, credential: Credential) -> SyncableProvider:
            if provider_class is not None:
                provider: SyncableProvider = provider_class(connector, credential)
                return provider
            return DescriptorProvider(descriptor, connector, credential, runtime)

        def validate_credential(config: dict[str, Any]) -> dict[str, Any]:
            return credential_validator.validate(config)

        def validate_connector(config: dict[str, Any], credential_config: dict[str, Any] | None) -> dict[str, Any]:
            return connector_validator.validate(config, credential_config)

        return self.register(
            ProviderType(
                id=descriptor.id,
                name=descriptor.name,
                description=descriptor.description,
                kind="descriptor",
                source=source,
                credential_fields=descriptor.credential_fields,
                connector_fields=descriptor.connector_fields,
                credential_validator=validate_credential,
                connector_validator=validate_connector,
                syncable=True,
                cloud=False,
                descriptor=descriptor,
                factory=factory,
                origin=origin,
                logo=descriptor.logo,
                logo_dark=descriptor.logo_dark,
                docs_url=descriptor.docs_url,
                beta=descriptor.beta,
            )
        )

    def replace_custom(self, descriptors: list[ProviderDescriptor]) -> tuple[list[str], list[str], list[str]]:
        """Make the set of ``custom`` (database) providers exactly ``descriptors``.

        Only differences are applied: unchanged descriptors keep their registered
        validators and factories, so calling this on every safety-net reload is
        a comparison, not a rebuild. Returns ``(added, updated, removed)`` ids.
        """
        wanted = {d.id: d for d in descriptors}
        removed = [t.id for t in self._types.values() if t.source == "custom" and t.id not in wanted]
        for type_id in removed:
            self.unregister(type_id)
        added: list[str] = []
        updated: list[str] = []
        for descriptor in descriptors:
            existing = self._types.get(descriptor.id)
            if existing is not None and existing.source != "custom":
                logger.warning(
                    "Custom provider shadows a built-in id and was skipped", provider_id=descriptor.id
                )
                continue
            if existing is not None and existing.descriptor == descriptor:
                continue
            self.register_descriptor(descriptor, "custom", origin="database")
            (updated if existing is not None else added).append(descriptor.id)
        return added, updated, removed

    # --- lookup --------------------------------------------------------------------

    def get(self, type_id: str) -> ProviderType | None:
        return self._types.get(type_id)

    def require(self, type_id: str) -> ProviderType:
        ptype = self._types.get(type_id)
        if ptype is None:
            raise UnknownProviderError(f"Unknown credential type: {type_id}")
        return ptype

    def declared_countries(self, connector: Connector, credential: Credential | None) -> list[str]:
        """The countries ``connector`` declares for ``-cc-`` routing, as the feed compiler derives them.

        Raises what the type's factory raises.
        """
        provider = self.descriptor_provider(connector, credential)
        return provider.countries if provider is not None else connector.countries

    def audit_masked(self, scope: FieldScope, *type_ids: str) -> list[str]:
        """What an audit entry masks of a ``scope`` config of these provider types: each one's secret fields as
        ``config.<key>``, or every key while one of them is no longer registered."""
        masked: list[str] = []
        for type_id in type_ids:
            ptype = self._types.get(type_id)
            if ptype is None:
                return ["config.*"]
            fields = ptype.credential_fields if scope == "credential" else ptype.connector_fields
            masked.extend(f"config.{spec.key}" for spec in fields if spec.secret)
        return masked

    def country_list_key(self, type_id: str) -> str | None:
        """The connector config key a type lists countries under; None when its connectors list none."""
        ptype = self._types.get(type_id)
        if ptype is None:
            return None
        return next((f.key for f in ptype.connector_fields if FieldSetValidator.is_country_field(f)), None)

    def size_key(self, type_id: str) -> str | None:
        """The connector config key a type keeps Maximum proxies under; None when its connectors have none."""
        ptype = self._types.get(type_id)
        return ptype.size_key if ptype is not None else None

    def list(self) -> list[ProviderType]:
        return sorted(self._types.values(), key=lambda t: (t.kind != "code", t.name.lower()))

    def ids(self) -> set[str]:
        return set(self._types)

    def is_syncable(self, type_id: str) -> bool:
        ptype = self._types.get(type_id)
        return bool(ptype and ptype.syncable)

    def is_cloud(self, type_id: str) -> bool:
        ptype = self._types.get(type_id)
        return bool(ptype and ptype.cloud)

    def create_provider(self, connector: Connector, credential: Credential) -> SyncableProvider | None:
        ptype = self._types.get(credential.type)
        if ptype is None or ptype.factory is None:
            return None
        return ptype.factory(connector, credential)

    def descriptor_provider(self, connector: Connector, credential: Credential | None) -> DescriptorProvider | None:
        """The connector's descriptor provider, built from ``credential``; raises what the type's factory raises.

        None without a credential, for a type with no factory, and for a provider that is not a descriptor provider.
        """
        if credential is None:
            return None
        provider = self.create_provider(connector, credential)
        return provider if isinstance(provider, DescriptorProvider) else None

    # --- validation -------------------------------------------------------------

    def validate_credential_config(self, type_id: str, config: dict[str, Any]) -> dict[str, Any]:
        return self.require(type_id).credential_validator(config)

    def validate_connector_config(
        self, type_id: str, config: dict[str, Any], credential_config: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return self.require(type_id).connector_validator(config, credential_config)

    def reset(self) -> None:
        self._types.clear()


def build_registry(
    *,
    runtime: SdkRuntime | None = None,
    providers_dir: Path | None = None,
    include_plugins: bool = True,
) -> ProviderRegistry:
    """Assemble a registry with code types, built-ins, operator files and plugins."""
    registry = ProviderRegistry(runtime)
    for definition in code_provider_definitions():
        registry.register_code_type(
            type_id=definition["id"],
            name=definition["name"],
            description=definition["description"],
            credential_fields=definition["credential_fields"],
            connector_fields=definition["connector_fields"],
            cloud=definition["cloud"],
        )
    for loaded in load_builtin_descriptors():
        registry.register_descriptor(loaded.descriptor, "builtin", loaded.origin)
    if providers_dir is not None:
        for loaded in load_directory(providers_dir):
            try:
                registry.register_descriptor(loaded.descriptor, "file", loaded.origin)
                logger.info(
                    "Loaded operator provider descriptor",
                    provider_id=loaded.descriptor.id,
                    path=loaded.origin,
                    egress_hosts=loaded.descriptor.egress_hosts(),
                )
            except ValueError as exc:
                logger.error("Skipping provider descriptor", path=loaded.origin, error=str(exc))
    if include_plugins:
        for plugin in load_entry_points():
            try:
                registry.register_descriptor(
                    plugin.descriptor, "plugin", plugin.origin, provider_class=plugin.provider_class
                )
                logger.info("Loaded provider plugin", provider_id=plugin.descriptor.id, origin=plugin.origin)
            except ValueError as exc:
                logger.error("Skipping provider plugin", origin=plugin.origin, error=str(exc))
    return registry


def egress_policy_from_settings(settings: Any) -> EgressPolicy:
    """The egress guard's knobs from application settings, for descriptor calls and IP database downloads alike."""
    return EgressPolicy(
        allow_http=bool(settings.provider_egress_allow_http),
        allow_private=bool(settings.provider_egress_allow_private),
        pin_dns=not bool(settings.provider_egress_allow_private),
    )


def runtime_from_settings(settings: Any) -> SdkRuntime:
    """Build the SDK runtime from application settings."""
    return SdkRuntime(
        egress_policy=egress_policy_from_settings(settings),
        http_timeout_seconds=float(settings.provider_http_timeout_seconds),
        max_response_bytes=int(settings.provider_http_max_response_bytes),
    )


def registry_from_settings(settings: Settings) -> ProviderRegistry:
    """The registry a process builds at start: the code types and the built-in, operator and plugin descriptors.

    The provider store applies the custom (database) descriptors to it afterwards, and again whenever they change.
    """
    providers_dir = Path(settings.providers_dir) if settings.providers_dir else None
    return build_registry(runtime=runtime_from_settings(settings), providers_dir=providers_dir)


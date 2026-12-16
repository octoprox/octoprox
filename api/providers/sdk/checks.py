# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The checks a descriptor passes before it is saved, tested or asked for options: egress, expressions and what a proxy
type's templates and metadata may use, no network.

A stored descriptor is loaded without them, so one that a later rule refuses keeps serving until it is next edited.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from api.geo import models as geo_models
from api.models import location
from api.providers.sdk import strategies
from api.providers.sdk.descriptor import TemplateSpec
from api.providers.sdk.egress import EgressDeniedError, EgressGuard
from api.providers.sdk.extract import ExtractionError, ValueExtractor
from api.providers.sdk.templating import TemplateRenderer

if TYPE_CHECKING:
    from api.providers.sdk.descriptor import ProviderDescriptor, ProxyTypeSpec, Template
    from api.providers.sdk.egress import EgressPolicy

# The proxy metadata keys Octoprox itself writes on the rows a descriptor renders, or reads from them: every ``META_``
# constant of the modules that name them. A type's metadata cannot use one, since each sync would overwrite or drop it.
RUNTIME_METADATA_KEYS = frozenset(
    value
    for module in (strategies, geo_models, location)
    for name, value in vars(module).items()
    if name.startswith("META_")
)


def static_checks(
    descriptor: ProviderDescriptor, policy: EgressPolicy
) -> tuple[list[str], list[str]]:
    """Egress, expression and template checks that need no network; returns ``(errors, warnings)``."""
    errors: list[str] = []
    warnings: list[str] = []
    guard = EgressGuard(policy)
    for call in descriptor.iter_calls():
        try:
            guard.check_static(call.url)
        except EgressDeniedError as exc:
            errors.append(str(exc))
    for host in descriptor.gateway_hosts():
        if "{" in host:
            continue
        try:
            EgressGuard(policy).check_static(f"https://{host}/")
        except EgressDeniedError as exc:
            errors.append(f"gateway host: {exc}")
    extractor = ValueExtractor()
    for path in _all_expressions(descriptor):
        try:
            extractor.validate_expression(path)
        except ExtractionError as exc:
            errors.append(str(exc))
    known_fields = {f"credential.{f.key}" for f in descriptor.credential_fields} | {
        f"connector.{f.key}" for f in descriptor.connector_fields
    }
    if descriptor.validation is not None:
        known_fields |= {f"credential.{k}" for k in descriptor.validation.capture}
    country_field = descriptor.country_field()
    for ptype in descriptor.proxy_types:
        errors.extend(_index_errors(ptype))
        errors.extend(_reserved_metadata_errors(ptype))
        for template in (ptype.host, ptype.username, ptype.password):
            for path in TemplateRenderer.referenced_paths(template):
                if path.startswith(("credential.", "connector.")) and path not in known_fields:
                    warnings.append(f"proxy type '{ptype.key}' references unknown field '{path}'")
                elif country_field is not None and path == f"connector.{country_field.key}":
                    warnings.append(
                        f"proxy type '{ptype.key}' reads the connector's country list through '{path}'; "
                        "use {geo.country} for the country a slot or request targets"
                    )
    if not descriptor.credential_fields:
        warnings.append("descriptor has no credential fields")
    return errors, warnings


def _index_errors(ptype: ProxyTypeSpec) -> list[str]:
    """The templates that read ``index``, as a placeholder or in a part's ``when``, of a type whose proxies are rendered
    again without it: a session type's (a dynamic gateway's and its UDP relay's too), and a fixed port type's unless its
    metadata keeps the index."""
    if ptype.mode == "session":
        reason = "which is empty for session types; only port mode types have an index"
    elif ptype.port_strategy == "fixed" and ptype.metadata.get("index") != "{index}":
        reason = 'which a fixed port type keeps only with the metadata index: "{index}"'
    else:
        return []
    return [
        f"proxy type '{ptype.key}': {name} reads index, {reason}"
        for name, template in _rendered_templates(ptype)
        if "index" in _template_paths(template)
    ]


def _reserved_metadata_errors(ptype: ProxyTypeSpec) -> list[str]:
    """The type's metadata keys that Octoprox sets on proxies itself."""
    return [
        f"proxy type '{ptype.key}': metadata key '{key}' is a name Octoprox sets on proxies itself, so each sync would "
        "overwrite or remove it; choose another name"
        for key in ptype.metadata
        if key in RUNTIME_METADATA_KEYS
    ]


def _rendered_templates(ptype: ProxyTypeSpec) -> list[tuple[str, Template | None]]:
    """Every template a gateway type renders for its proxies, by the name the descriptor gives it."""
    templates: list[tuple[str, Template | None]] = [
        ("host", ptype.host),
        ("port", ptype.port_template),
        ("username", ptype.username),
        ("password", ptype.password),
    ]
    if ptype.udp is not None:
        templates += [("udp.port", ptype.udp.port_template), ("udp.username_suffix", ptype.udp.username_suffix)]
    templates += [(f"metadata.{key}", template) for key, template in ptype.metadata.items()]
    return templates


def _template_paths(template: Template | None) -> set[str]:
    """The variable paths a template reads: its placeholders, whatever their filters, and the fields its parts test."""
    paths = TemplateRenderer.referenced_paths(template)
    if isinstance(template, TemplateSpec):
        for part in template.parts:
            conditions = part.when if isinstance(part.when, list) else [part.when] if part.when is not None else []
            paths |= {condition.field for condition in conditions}
    return paths


def _all_expressions(descriptor: ProviderDescriptor) -> list[str]:
    """Every extraction expression in the descriptor: its auth flows', options', validation's and proxy types'."""
    paths: list[str] = []

    def add(source: Any) -> None:
        if source is None:
            return
        paths.append(source if isinstance(source, str) else source.path)

    for flow in descriptor.auth.values():
        add(flow.token_path)
    for source in descriptor.options.values():
        add(source.items)
        add(source.value)
        add(source.label)
        add(source.description)
        add(source.filter)
        for value in source.extra.values():
            add(value)
        for enrich in source.enrich:
            add(enrich.when)
            for value in enrich.merge.values():
                add(value)
    if descriptor.validation is not None:
        add(descriptor.validation.success)
        for value in descriptor.validation.capture.values():
            add(value)
    for ptype in descriptor.proxy_types:
        if ptype.known_ips is not None:
            add(ptype.known_ips.items)
            add(ptype.known_ips.ip)
            add(ptype.known_ips.country)
        if ptype.source is not None:
            list_sources: list[Any] = [
                ptype.source.items,
                ptype.source.host,
                ptype.source.port,
                ptype.source.username,
                ptype.source.password,
                ptype.source.protocol,
                ptype.source.country,
                ptype.source.identity,
                ptype.source.filter,
            ]
            for value in list_sources:
                add(value)
        if ptype.discovery is not None and ptype.discovery.ip_path != "@text":
            add(ptype.discovery.ip_path)
    return paths

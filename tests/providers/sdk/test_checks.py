# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The static checks on what a proxy type's templates and metadata may use, run when a descriptor is saved or tested.

A session type's proxies, a dynamic gateway's too, are rendered again on each sync from their session id alone, so
``{index}`` is refused there; port types keep it. A type's metadata cannot reuse a key Octoprox sets on proxies itself.
"""

from typing import Any

import pytest

from api.geo.models import (
    META_COUNTRY,
    META_DISCOVERED_IP,
    META_DYNAMIC_SESSIONS,
    META_GEO_COUNTRY,
    META_VENDOR_CITY,
)
from api.models.location import META_MANUAL_LOCATION
from api.providers.registry import build_registry
from api.providers.sdk.checks import RUNTIME_METADATA_KEYS, static_checks
from api.providers.sdk.descriptor import ProviderDescriptor
from api.providers.sdk.egress import EgressPolicy
from api.providers.sdk.strategies import (
    META_PROVIDER,
    META_PROXY_TYPE,
    META_SESSION_ID,
    META_TYPE_KEYS,
    META_TYPE_TAGS,
)
from api.providers.store import ProviderStore

SESSION: dict[str, Any] = {
    "key": "res",
    "label": "Residential",
    "mode": "session",
    "host": "gw.acme.test",
    "port": 9000,
    "username": {"parts": [{"text": "{credential.username}"}, {"text": "session-{session_id}"}]},
    "password": "{credential.password}",
    "tags": ["acme"],
    "metadata": {"country_code": "{geo.country}"},
}
PORT: dict[str, Any] = {**SESSION, "key": "isp", "label": "ISP", "mode": "port"}

# Where a session type can place {index}: the error names the template, and each placeholder form is caught.
SESSION_INDEX_CASES: list[tuple[str, dict[str, Any]]] = [
    ("host", {"host": "gw-{index}.acme.test"}),
    ("port", {"port": "90{index}"}),
    ("username", {"username": "{credential.username}-slot-{index}"}),
    ("username", {"username": {"parts": [{"text": "{credential.username}"}, {"text": "slot-{index|or:0}"}]}}),
    ("username", {"username": {"parts": [{"text": "{credential.username}"}, {"text": "first", "when": {"field": "index"}}]}}),
    (
        "username",
        {
            "username": {
                "separator": "_",
                "parts": [
                    {"text": "{credential.username}"},
                    {"text": "pool", "when": [{"field": "credential.username"}, {"field": "index", "negate": True}]},
                ],
            }
        },
    ),
    ("password", {"password": "{credential.password}{index|upper}"}),
    ("udp.port", {"udp": {"port": "{index}"}}),
    ("udp.username_suffix", {"udp": {"port": 1080, "username_suffix": "-slot-{index}"}}),
    ("metadata.slot", {"metadata": {"slot": "{index}"}}),
]


def spec(*types: dict[str, Any]) -> dict[str, Any]:
    """A custom descriptor with ``types``, whose session types a connector may run as a pool or dynamically."""
    return {
        "id": "acme",
        "name": "Acme",
        "credential_fields": [
            {"key": "username", "label": "User", "required": True},
            {"key": "password", "label": "Pass", "type": "password", "secret": True, "required": True},
            {"key": "product", "label": "Product", "type": "select", "options": [{"value": t["key"], "label": t["label"]} for t in types]},
        ],
        "connector_fields": [
            {"key": "num_proxies", "label": "N", "type": "number", "default": 1, "min": 1},
            {
                "key": "session_mode",
                "label": "Sessions",
                "type": "select",
                "default": "pool",
                "options": [{"value": "pool", "label": "Pool"}, {"value": "dynamic", "label": "Dynamic"}],
            },
        ],
        "proxy_type_field": "credential.product",
        "proxy_types": list(types),
    }


def errors_of(document: dict[str, Any]) -> list[str]:
    errors, _warnings = static_checks(ProviderDescriptor.model_validate(document), EgressPolicy())
    return errors


class TestIndex:
    @pytest.mark.parametrize(("name", "change"), SESSION_INDEX_CASES)
    def test_a_session_type_is_refused_index_in_any_template(self, name: str, change: dict[str, Any]) -> None:
        assert errors_of(spec({**SESSION, **change})) == [
            f"proxy type 'res': {name} reads index, which is empty for session types; only port mode types have an index"
        ]

    def test_a_port_type_keeps_index(self) -> None:
        port = {
            **PORT,
            "host": "gw-{index}.acme.test",
            "port": "90{index}",
            "username": {"parts": [{"text": "{credential.username}"}, {"text": "slot-{index|or:0}", "when": {"field": "index"}}]},
            "password": "{credential.password}{index}",
            "metadata": {"index": "{index}"},
        }
        assert errors_of(spec(port, SESSION)) == []

    def test_each_template_is_named_and_only_the_session_type_is_refused(self) -> None:
        session = {**SESSION, "username": "{credential.username}-{index}", "metadata": {"slot": "{index}"}}
        assert [error.split(" reads ")[0] for error in errors_of(spec(session, {**PORT, "metadata": {"slot": "{index}"}}))] == [
            "proxy type 'res': username",
            "proxy type 'res': metadata.slot",
        ]

    def test_a_fixed_port_type_keeps_index_only_with_the_index_metadata(self) -> None:
        fixed = {**PORT, "port_strategy": "fixed", "username": "{credential.username}-slot-{index}"}
        assert errors_of(spec(fixed)) == [
            "proxy type 'isp': username reads index, which a fixed port type keeps only with the metadata index: "
            '"{index}"'
        ]
        assert errors_of(spec({**fixed, "metadata": {"slot": "n{index}"}})) == [
            "proxy type 'isp': username reads index, which a fixed port type keeps only with the metadata index: "
            '"{index}"',
            "proxy type 'isp': metadata.slot reads index, which a fixed port type keeps only with the metadata index: "
            '"{index}"',
        ]
        assert errors_of(spec({**fixed, "metadata": {"index": "{index}"}})) == []

    def test_index_as_text_is_no_placeholder(self) -> None:
        assert errors_of(spec({**SESSION, "username": "{credential.username}-index-{session_id}"})) == []


class TestReservedMetadataKeys:
    @pytest.mark.parametrize(
        "key",
        [
            META_PROVIDER,
            META_PROXY_TYPE,
            META_SESSION_ID,
            META_TYPE_KEYS,
            META_TYPE_TAGS,
            META_COUNTRY,
            META_GEO_COUNTRY,
            META_VENDOR_CITY,
            META_DISCOVERED_IP,
            META_DYNAMIC_SESSIONS,
            META_MANUAL_LOCATION,
        ],
    )
    @pytest.mark.parametrize("ptype", [SESSION, PORT], ids=["session", "port"])
    def test_a_key_octoprox_sets_is_refused(self, ptype: dict[str, Any], key: str) -> None:
        assert errors_of(spec({**ptype, "metadata": {"zone": "{connector.num_proxies}", key: "x"}})) == [
            f"proxy type '{ptype['key']}': metadata key '{key}' is a name Octoprox sets on proxies itself, so each sync "
            "would overwrite or remove it; choose another name"
        ]

    def test_the_keys_come_from_every_module_that_names_them(self) -> None:
        assert {META_TYPE_KEYS, META_SESSION_ID, META_COUNTRY, META_DYNAMIC_SESSIONS, META_MANUAL_LOCATION} <= RUNTIME_METADATA_KEYS


def test_a_stored_descriptor_that_breaks_a_rule_still_loads() -> None:
    """The checks run on save and test, never on load: a provider stays registered until it is next edited."""
    document = spec({**SESSION, "username": "{credential.username}-{index}", "metadata": {META_COUNTRY: "{geo.country}"}})
    assert len(errors_of(document)) == 2
    registry = build_registry(include_plugins=False)
    assert ProviderStore(registry, None).apply_specs([document])
    ptype = registry.get("acme")
    assert ptype is not None and ptype.source == "custom"


def test_every_builtin_passes(builtins: dict[str, ProviderDescriptor]) -> None:
    errors = {provider_id: static_checks(descriptor, EgressPolicy())[0] for provider_id, descriptor in builtins.items()}
    assert errors == dict.fromkeys(builtins, [])

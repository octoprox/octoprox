# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""A built-in provider given a UDP relay on its proxy types of sessions, for tests of HTTP/3 (UDP)."""

from collections.abc import Sequence
from typing import Any

from api.providers.registry import ProviderRegistry
from api.providers.sdk.descriptor import FieldSpec, UdpSpec


def with_udp(
    registry: ProviderRegistry,
    provider_id: str = "oxylabs",
    *,
    connector_fields: Sequence[dict[str, Any]] = (),
    **udp: Any,
) -> ProviderRegistry:
    """``registry``, changed in place (never a shared one): ``provider_id``'s proxy types of sessions declare the relay
    ``udp`` (port 1080 unless given), as a ``udp`` block in its YAML would, and its connectors take ``connector_fields``
    besides their own."""
    ptype = registry.get(provider_id)
    assert ptype is not None and ptype.descriptor is not None
    spec = UdpSpec(**{"port": 1080, **udp})
    types = [
        t.model_copy(update={"udp": spec}) if t.mode == "session" else t
        for t in ptype.descriptor.proxy_types
    ]
    fields = [
        *ptype.descriptor.connector_fields,
        *(FieldSpec(**field) for field in connector_fields),
    ]
    descriptor = ptype.descriptor.model_copy(
        update={"proxy_types": types, "connector_fields": fields}
    )
    registry.register_descriptor(descriptor, ptype.source, ptype.origin)
    return registry

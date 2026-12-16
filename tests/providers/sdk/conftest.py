# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Shared fixtures for provider SDK tests.

Vendor APIs are replaced by ``httpx.MockTransport`` handlers; the egress
policy is relaxed so no DNS lookups happen. Discovery requests (normally
routed *through* a proxy) get their own mock factory so tests can assert on
the proxy URL that would have been used.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from api.models.connector import Connector
from api.models.credential import Credential
from api.providers.sdk.descriptor import ProviderDescriptor
from api.providers.sdk.egress import EgressPolicy
from api.providers.sdk.loader import descriptor_from_dict, load_builtin_descriptors
from api.providers.sdk.provider import DescriptorProvider, SdkRuntime

Handler = Callable[[httpx.Request], httpx.Response]

TEST_POLICY = EgressPolicy(allow_http=True, allow_private=True, pin_dns=False)


@dataclass
class MockVendor:
    """Records requests made to the vendor API and to discovery endpoints."""

    api_handler: Handler
    discovery_handler: Handler | None = None
    api_requests: list[httpx.Request] = field(default_factory=list)
    discovery_requests: list[tuple[str, httpx.Request]] = field(default_factory=list)

    def runtime(self) -> SdkRuntime:
        def api_client() -> httpx.AsyncClient:
            def handler(request: httpx.Request) -> httpx.Response:
                self.api_requests.append(request)
                return self.api_handler(request)

            return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

        def proxied_client(proxy_url: str, timeout: float) -> httpx.AsyncClient:
            def handler(request: httpx.Request) -> httpx.Response:
                self.discovery_requests.append((proxy_url, request))
                assert self.discovery_handler is not None
                return self.discovery_handler(request)

            return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=timeout)

        return SdkRuntime(
            egress_policy=TEST_POLICY,
            client_factory=api_client,
            proxied_client_factory=proxied_client,
        )


@pytest.fixture
def builtins() -> dict[str, ProviderDescriptor]:
    return {d.descriptor.id: d.descriptor for d in load_builtin_descriptors()}


def make_credential(type_id: str, config: dict[str, object], credential_id: str = "cred-1") -> Credential:
    return Credential(id=credential_id, name=f"{type_id} credential", type=type_id, project_id="proj-1", config=config)


def make_connector(type_id: str, config: dict[str, object], connector_id: str = "conn-1") -> Connector:
    return Connector(
        id=connector_id,
        name=f"{type_id} connector",
        credential_id="cred-1",
        credential_type=type_id,
        project_id="proj-1",
        config=config,
    )


def json_response(payload: object, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


# Two session products picked on the credential, as Oxylabs, Decodo and NetNut pick theirs: "web" over HTTP on a
# gateway the connector may name, "socks" over SOCKS5 on its own host and port. Each sets a metadata key of its own.
PRODUCTS: dict[str, Any] = {
    "id": "products",
    "name": "Products",
    "credential_fields": [
        {
            "key": "product",
            "label": "Product",
            "type": "select",
            "default": "web",
            "options": [{"value": "web", "label": "Web"}, {"value": "socks", "label": "SOCKS"}],
        },
        {"key": "username", "label": "U", "required": True},
        {"key": "password", "label": "P", "type": "password", "secret": True, "required": True},
    ],
    "connector_fields": [
        {
            "key": "session_mode",
            "label": "S",
            "type": "select",
            "default": "pool",
            "options": [{"value": "pool", "label": "p"}, {"value": "dynamic", "label": "d"}],
        },
        {"key": "num_proxies", "label": "N", "type": "number", "default": 1},
        {"key": "gateway", "label": "Gateway"},
        {"key": "gateway_port", "label": "Gateway port"},
    ],
    "proxy_type_field": "credential.product",
    "proxy_types": [
        {
            "key": "web",
            "label": "Web",
            "mode": "session",
            "host": "{connector.gateway|or:web.example}",
            "port": "{connector.gateway_port|or:8000}",
            "username": "{credential.username}-web-{session_id}",
            "password": "{credential.password}",
            "tags": ["web"],
            "metadata": {"plan": "web"},
        },
        {
            "key": "socks",
            "label": "SOCKS",
            "mode": "session",
            "protocol": "socks5",
            "host": "socks.example",
            "port": 1080,
            "username": "{credential.username}-socks-{session_id}",
            "password": "{credential.password}",
            "tags": ["socks"],
            "metadata": {"tier": "socks"},
        },
    ],
}


def products(
    runtime: SdkRuntime, product: str, spec: dict[str, Any] = PRODUCTS, **connector_config: object
) -> DescriptorProvider:
    """A connector of :data:`PRODUCTS`, or of the edit of it ``spec``, on a credential picking ``product``."""
    credential = make_credential("products", {"product": product, "username": "alice", "password": "pw"})
    connector = make_connector("products", dict(connector_config))
    return DescriptorProvider(descriptor_from_dict(spec), connector, credential, runtime)


def edited_products(product: str, **changes: object) -> dict[str, Any]:
    """:data:`PRODUCTS` with the proxy type ``product`` changed, as an edit of the YAML that keeps its key would."""
    return {
        **PRODUCTS,
        "proxy_types": [{**ptype, **changes} if ptype["key"] == product else ptype for ptype in PRODUCTS["proxy_types"]],
    }

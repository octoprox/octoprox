# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""What the MCP tests share: MCP-only tokens of each role, raw JSON-RPC on both protocol paths, and the SDK's client.

The api app runs under ``async_client`` (no default headers), so each request names its own token; the install's
public URL is the test client's, as an install behind its own name sets it.
"""

from __future__ import annotations

import itertools
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, NamedTuple
from uuid import uuid4

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.testclient import TestClient

from api.core.config import Settings
from tests.conftest import on_app_loop

LEGACY = "2025-11-25"
MODERN = "2026-07-28"
BASE_URL = "http://testserver"
_ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
# What a 2026-07-28 client sends with every request instead of a handshake.
MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "tests", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


@pytest.fixture
def test_settings(test_settings: Settings) -> Settings:
    """The test settings with the test client's address as the public URL."""
    test_settings.public_url = BASE_URL
    return test_settings


def issue_token(
    client: TestClient, admin: dict[str, str], role: str, *, mcp_only: bool = True
) -> str:
    """The secret of a token the admin issues to a new service account of ``role``."""
    account = client.post(
        "/api/v1/users/service-accounts",
        json={"username": f"assistant-{role}-{uuid4().hex[:8]}", "role": role},
        headers=admin,
    )
    assert account.status_code == 201, account.text
    created = client.post(
        f"/api/v1/users/{account.json()['id']}/tokens",
        json={"name": f"{role} assistant", "mcp_only": mcp_only},
        headers=admin,
    )
    assert created.status_code == 201, created.text
    return str(created.json()["token"])


@dataclass(frozen=True)
class Tokens:
    """An MCP-only token of each role, each its own service account's."""

    viewer: str
    editor: str
    admin: str


@pytest.fixture
def tokens(async_client: TestClient, auth_headers: dict[str, str]) -> Tokens:
    return Tokens(
        *(issue_token(async_client, auth_headers, role) for role in ("viewer", "editor", "admin"))
    )


class Asking(NamedTuple):
    """An MCP client of one role on one protocol path."""

    role: str
    mcp: McpClient


@pytest.fixture(
    params=[(role, path) for role in ("viewer", "editor", "admin") for path in (LEGACY, MODERN)],
    ids=lambda param: f"{param[0]}-{param[1]}",
)
def asking(request: pytest.FixtureRequest, async_client: TestClient, tokens: Tokens) -> Asking:
    role, path = request.param
    return Asking(role, McpClient(async_client, getattr(tokens, role), path))


class McpClient:
    """Raw JSON-RPC on ``/mcp`` with a token: the 2025-11-25 handshake path, or the 2026-07-28 stateless envelope."""

    def __init__(self, http: TestClient, token: str | None, protocol: str = LEGACY) -> None:
        self.http = http
        self.token = token
        self.protocol = protocol
        self._ids = itertools.count(1)

    def headers(self, method: str, name: str | None = None) -> dict[str, str]:
        headers = dict(_ACCEPT)
        if self.token is not None:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.protocol == MODERN:
            headers |= {"MCP-Protocol-Version": MODERN, "Mcp-Method": method}
            if name is not None:
                headers["Mcp-Name"] = name
        elif method != "initialize":
            headers["MCP-Protocol-Version"] = LEGACY
        return headers

    def post(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        name: str | None = None,
        **headers: str,
    ) -> httpx2.Response:
        """The answer to one request; ``headers`` replace those the protocol sends."""
        params = dict(params or {})
        if self.protocol == MODERN:
            params["_meta"] = MODERN_META
        body = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
        return self.http.post("/mcp", json=body, headers={**self.headers(method, name), **headers})

    def result(
        self, method: str, params: dict[str, Any] | None = None, *, name: str | None = None
    ) -> dict[str, Any]:
        response = self.post(method, params, name=name)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("application/json")
        body = response.json()
        assert "result" in body, body
        return dict(body["result"])

    def initialize(self) -> dict[str, Any]:
        """The handshake on the 2025 path; discovery on the 2026 one."""
        if self.protocol == MODERN:
            return self.result("server/discover")
        params = {
            "protocolVersion": LEGACY,
            "capabilities": {},
            "clientInfo": {"name": "tests", "version": "1"},
        }
        return self.result("initialize", params)

    def tools(self) -> list[dict[str, Any]]:
        return list(self.result("tools/list")["tools"])

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.result("tools/call", {"name": name, "arguments": arguments}, name=name)


def every_key(value: Any) -> set[str]:
    """Every key of every mapping in ``value``, at any depth: the fields of a schema or an answer."""
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in every_key(item)}
    if isinstance(value, list):
        return {key for item in value for key in every_key(item)}
    return set()


def sdk_session[T](
    client: TestClient, token: str, mode: str, use: Callable[[Client], Awaitable[T]]
) -> T:
    """``use`` of the SDK's own client in ``mode``, connected to the app's ``/mcp`` with ``token``."""

    async def run() -> T:
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=client.app),
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {token}"},
        )
        async with (
            http,
            Client(
                streamable_http_client(f"{BASE_URL}/mcp", http_client=http), mode=mode
            ) as session,
        ):
            return await use(session)

    return on_app_loop(client, run)

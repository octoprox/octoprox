# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""An AI assistant's write end to end: an editor's pause through /mcp on the api reaches the gateway by the feed, as an
edit in the UI does, and shows in the connector's History as the assistant's."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from tests.e2e.fakes import FakeUpstream
from tests.e2e.harness import (
    ROUTED_WITHIN_SECONDS,
    Cluster,
    Process,
    create_pool,
    created,
    start_split,
    until,
    until_routed,
)
from tests.mcp.conftest import MODERN, MODERN_META

pytestmark = pytest.mark.e2e


async def _assistant_token(api: Process, role: str) -> str:
    """The secret of an MCP-only token the admin issues to a new service account of ``role``."""
    account = await created(
        api,
        "/api/v1/users/service-accounts",
        {"username": f"assistant-{uuid4().hex[:8]}", "role": role},
    )
    token = await created(
        api,
        f"/api/v1/users/{account['id']}/tokens",
        {"name": f"{role} assistant", "mcp_only": True},
    )
    return str(token["token"])


async def _call(api: Process, token: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The structured answer of tool ``name`` over the 2026-07-28 path of the api's /mcp."""
    response = await api.http.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments, "_meta": MODERN_META},
        },
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MODERN,
            "Mcp-Method": "tools/call",
            "Mcp-Name": name,
        },
    )
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()["result"]
    assert result["isError"] is False, result
    answer: dict[str, Any] = result["structuredContent"]
    return answer


async def test_an_editor_s_pause_through_mcp_reaches_the_gateway_and_shows_in_history(
    cluster: Cluster, upstream: FakeUpstream
) -> None:
    roles = await start_split(cluster)
    pool = await create_pool(roles.api, upstream)
    await until_routed(roles.gateway, pool.proxy_id)
    router = roles.gateway.gateway.router
    assert [proxy.id for proxy in router.get_routable_proxies_for_project(pool.project_id)] == [
        pool.proxy_id
    ]
    token = await _assistant_token(roles.api, "editor")

    change = await _call(
        roles.api,
        token,
        "octoprox_set_connector",
        {"project": pool.project_id, "connector": "static", "enabled": False},
    )

    assert (change["changed"], change["before"]["enabled"], change["after"]["enabled"]) == (
        True,
        True,
        False,
    )
    await until(
        lambda: router.get_routable_proxies_for_project(pool.project_id) == [],
        within=ROUTED_WITHIN_SECONDS,
        what="the gateway routing nothing to the paused connector",
    )
    entries = (await roles.api.http.get(f"/api/v1/audit/connector/{pool.connector_id}")).json()[
        "entries"
    ]
    [paused] = [entry for entry in entries if entry["action"] == "updated"]
    assert paused["changes"] == {"enabled": [True, False]}
    assert paused["actor"].startswith("assistant-")
    assert (paused["details"]["auth_token"], paused["details"]["channel"]) == (
        "editor assistant",
        "mcp",
    )

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""What each role sees of /mcp's tools on both protocol paths: its own tools listed with their hints, and any other name,
one that exists or not, answered as a tool that does not exist. Also what the server says about itself."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from mcp.server.context import ServerRequestContext
from mcp.shared.exceptions import MCPError
from starlette.testclient import TestClient

from api.mcp.middleware import ToolVisibility
from api.mcp.server import WEBSITE_URL, install_icons
from api.models.mcp_catalogue import MCP_TOOLS
from api.models.user import UserRole
from tests.mcp.conftest import BASE_URL, LEGACY, MODERN, Asking, McpClient, Tokens

# What each role sees, in the order tools/list shows them.
SEEN = {
    role: [tool.name for tool in MCP_TOOLS if tool.visible_to(UserRole(role))]
    for role in ("viewer", "editor", "admin")
}


def refused(mcp: McpClient, name: str, arguments: dict[str, Any] | None = None) -> None:
    """A call of ``name`` answers ``mcp``'s caller as a tool that does not exist, with its path's status."""
    response = mcp.post("tools/call", {"name": name, "arguments": arguments or {}}, name=name)
    assert response.status_code == (400 if mcp.protocol == MODERN else 200), response.text
    error = response.json()["error"]
    assert (error["code"], error["message"]) == (-32602, f"Unknown tool: {name}")


class TestToolVisibility:
    def test_each_role_lists_its_own_tools(self, asking: Asking) -> None:
        listed = asking.mcp.result("tools/list")

        assert [tool["name"] for tool in listed["tools"]] == SEEN[asking.role]
        assert len(listed["tools"]) == (10 if asking.role == "viewer" else 14)
        if asking.mcp.protocol == MODERN:
            assert (listed["ttlMs"], listed["cacheScope"]) == (300_000, "private")

    @pytest.mark.parametrize("path", [LEGACY, MODERN])
    def test_a_viewer_calling_an_editor_s_tool_meets_one_that_does_not_exist(
        self, async_client: TestClient, tokens: Tokens, path: str
    ) -> None:
        mcp = McpClient(async_client, tokens.viewer, path)

        for name in [tool.name for tool in MCP_TOOLS if tool.name not in SEEN["viewer"]] + [
            "octoprox_nope"
        ]:
            refused(mcp, name)

    @pytest.mark.parametrize("path", [LEGACY, MODERN])
    def test_a_name_no_tool_has_is_answered_alike_for_every_role(
        self, async_client: TestClient, tokens: Tokens, path: str
    ) -> None:
        for token in (tokens.editor, tokens.admin):
            refused(McpClient(async_client, token, path), "octoprox_nope")

    def test_a_name_that_is_not_text_is_unknown_too(
        self, async_client: TestClient, tokens: Tokens
    ) -> None:
        response = McpClient(async_client, tokens.admin).post(
            "tools/call", {"name": ["octoprox_ip"], "arguments": {}}
        )

        error = response.json()["error"]
        assert (response.status_code, error["code"], error["message"]) == (
            200,
            -32602,
            "Unknown tool: ['octoprox_ip']",
        )

    async def test_without_a_caller_it_shows_and_calls_nothing(self) -> None:
        """Outside a request /mcp's auth step resolved, as when the middleware is mis-wired, it fails closed."""
        visibility = ToolVisibility()

        async def listed(_ctx: Any) -> dict[str, Any]:
            return {"tools": [{"name": tool.name} for tool in MCP_TOOLS], "ttlMs": 300_000}

        listing = cast(
            ServerRequestContext[Any, Any], SimpleNamespace(method="tools/list", params={})
        )
        call = cast(
            ServerRequestContext[Any, Any],
            SimpleNamespace(method="tools/call", params={"name": "octoprox_ip"}),
        )

        assert await visibility(listing, listed) == {"tools": [], "ttlMs": 300_000}
        with pytest.raises(MCPError, match="Unknown tool: octoprox_ip"):
            await visibility(call, listed)


class TestHints:
    def test_each_write_says_what_a_call_does(
        self, async_client: TestClient, tokens: Tokens
    ) -> None:
        listed = {
            tool["name"]: tool["annotations"]
            for tool in McpClient(async_client, tokens.admin).tools()
        }

        hints = {
            name: (
                hint["readOnlyHint"],
                hint["destructiveHint"],
                hint["idempotentHint"],
                hint["openWorldHint"],
            )
            for name, hint in listed.items()
        }
        assert hints["octoprox_report_exits"] == (False, False, False, False)
        for name in ("octoprox_mute", "octoprox_unmute", "octoprox_unquarantine"):
            assert hints[name] == (False, False, True, False), name
        # Pausing a cloud connector terminates its instances.
        assert hints["octoprox_set_connector"] == (False, True, True, False)
        assert all(hints[name] == (True, False, True, False) for name in SEEN["viewer"][:8])


class TestServerInfo:
    @pytest.mark.parametrize("path", [LEGACY, MODERN])
    def test_the_server_names_its_site_and_the_install_s_own_icons(
        self, async_client: TestClient, tokens: Tokens, path: str
    ) -> None:
        answer = McpClient(async_client, tokens.viewer, path).initialize()
        info = (
            answer["serverInfo"]
            if path == LEGACY
            else answer["_meta"]["io.modelcontextprotocol/serverInfo"]
        )

        assert info["websiteUrl"] == WEBSITE_URL
        assert [(icon["src"], icon["mimeType"]) for icon in info["icons"]] == [
            (f"{BASE_URL}/web-app-manifest-192x192.png", "image/png"),
            (f"{BASE_URL}/favicon.svg", "image/svg+xml"),
        ]

    def test_icons_follow_the_public_url_and_none_go_out_without_one(self) -> None:
        icons = install_icons("https://proxy.example.com/")

        assert (
            icons is not None
            and icons[0].src == "https://proxy.example.com/web-app-manifest-192x192.png"
        )
        assert install_icons("") is None

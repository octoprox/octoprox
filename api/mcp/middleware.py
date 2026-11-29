# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""What a caller of /mcp may see: the tools of their role, listed and callable, and no other name at all."""

from __future__ import annotations

from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS

from api.mcp.auth import McpAccessToken
from api.models.mcp_catalogue import MCP_TOOLS


class ToolVisibility:
    """Lists each caller only the tools their role may call, and answers a call of any other name, one that exists or
    not, as a tool that does not exist; with no caller resolved it shows none."""

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method == "tools/call":
            name = (ctx.params or {}).get("name")
            if not isinstance(name, str) or name not in self._visible():
                raise MCPError(code=INVALID_PARAMS, message=f"Unknown tool: {name}")
            return await call_next(ctx)
        if ctx.method != "tools/list":
            return await call_next(ctx)
        visible = self._visible()
        listed = await call_next(ctx)
        # The chain's innermost step answers with the result as sent, whose other keys (the cache hint) are kept.
        assert isinstance(listed, dict)
        return {**listed, "tools": [tool for tool in listed["tools"] if tool["name"] in visible]}

    @staticmethod
    def _visible() -> frozenset[str]:
        """The names of the tools the caller of the request being served may see."""
        token = McpAccessToken.current()
        if token is None:
            return frozenset()
        return frozenset(tool.name for tool in MCP_TOOLS if tool.visible_to(token.caller.role))

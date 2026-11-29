# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The MCP server of one api lifespan: the tools over this process's services, and how long a tool list keeps."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.caching import CacheHint
from mcp.server.mcpserver import MCPServer

from api import __version__
from api.mcp.context import McpProcess
from api.mcp.middleware import ToolVisibility
from api.mcp.tools import TOOLS

# How long a client may reuse a tool list, only for the caller it was listed for.
TOOLS_CACHE = CacheHint(ttl_ms=300_000, scope="private")


def build_server(process: McpProcess) -> MCPServer[McpProcess]:
    """A server whose lifespan hands every tool ``process``; one per lifespan, since its session manager runs once."""

    @asynccontextmanager
    async def lifespan(_: MCPServer[McpProcess]) -> AsyncIterator[McpProcess]:
        yield process

    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    server: MCPServer[McpProcess] = MCPServer(
        "octoprox",
        title="Octoprox",
        version=__version__,
        lifespan=lifespan,
        middleware=[ToolVisibility()],
        cache_hints={"tools/list": TOOLS_CACHE},
        subscriptions=False,
    )
    # MCPServer() runs logging.basicConfig, which gives a root logger without a handler one of its own; the
    # process's logging is setup_logging's, so the root logger is left as it was.
    for handler in list(root.handlers):
        if handler not in handlers:
            root.removeHandler(handler)
    root.setLevel(level)
    for spec in TOOLS:
        spec.register(server)
    return server

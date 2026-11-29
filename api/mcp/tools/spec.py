# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""How a tool is offered and called: its catalogue entry and description, and the wrapper that answers its errors."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import structlog
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from api.models.mcp_catalogue import McpTool
from api.services.errors import USER_ERRORS, UnavailableError, store_error_text, unavailable_store

logger = structlog.get_logger()


@dataclass(frozen=True)
class ToolSpec:
    """One tool: its catalogue entry, its function, what it tells an assistant, and how long a read may take.

    A write has no timeout: stopped after its commit, it would leave a change nobody was told of.
    """

    tool: McpTool
    fn: Callable[..., Awaitable[Any]]
    description: str
    timeout_seconds: float | None = None

    def register(self, server: MCPServer[Any]) -> None:
        """Add the tool to ``server``, its errors answered with the message REST gives and a read cut at its timeout."""
        tool, fn, timeout = self.tool, self.fn, self.timeout_seconds

        @functools.wraps(fn)
        async def answered(*args: Any, **kwargs: Any) -> Any:
            deadline = asyncio.timeout(timeout)
            try:
                async with deadline:
                    return await fn(*args, **kwargs)
            except USER_ERRORS as exc:
                raise ToolError(str(exc)) from exc
            except Exception as exc:
                if deadline.expired():
                    raise ToolError(f"No answer within {timeout:g} s; try again shortly") from exc
                store = unavailable_store(exc)
                if store is None:
                    raise
                logger.warning(
                    "Tool refused: a store cannot be reached",
                    store=store,
                    tool=tool.name,
                    error=store_error_text(exc),
                )
                raise ToolError(str(UnavailableError.of_store(store))) from exc

        server.add_tool(
            answered,
            name=tool.name,
            title=tool.title,
            description=self.description,
            annotations=ToolAnnotations(
                title=tool.title,
                read_only_hint=not tool.changes,
                destructive_hint=tool.destructive,
                idempotent_hint=tool.idempotent,
                open_world_hint=False,
            ),
            structured_output=True,
        )

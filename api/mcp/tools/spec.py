# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""How a tool is offered and called: its catalogue entry and description, and the wrapper that answers its errors."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel

from api.models.mcp_catalogue import McpTool
from api.services.errors import USER_ERRORS, UnavailableError, store_error_text, unavailable_store

logger = structlog.get_logger()


def with_utc_offsets(value: Any) -> Any:
    """``value`` with each time in it that has no offset marked UTC, as the tables store times: an outputSchema's
    date-time is RFC 3339, which needs the offset, and a client checking formats refuses an answer without it."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value
    if isinstance(value, BaseModel):
        return value.model_copy(update={name: with_utc_offsets(item) for name, item in value})
    if isinstance(value, dict):
        return {key: with_utc_offsets(item) for key, item in value.items()}
    if isinstance(value, list):
        return [with_utc_offsets(item) for item in value]
    if type(value) is tuple:
        return tuple(with_utc_offsets(item) for item in value)
    return value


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
        """Add the tool to ``server``, its answer's times marked UTC, its errors answered with the message REST gives
        and a read cut at its timeout."""
        tool, fn, timeout = self.tool, self.fn, self.timeout_seconds

        @functools.wraps(fn)
        async def answered(*args: Any, **kwargs: Any) -> Any:
            deadline = asyncio.timeout(timeout)
            try:
                async with deadline:
                    return with_utc_offsets(await fn(*args, **kwargs))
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

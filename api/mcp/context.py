# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""What a tool gets besides its arguments: the caller /mcp resolved, this process's services and the request's id.

The types are imported at run time: the library builds each tool's injected parameters from them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any

from mcp.server.mcpserver import Context, Resolve

from api.core.audit import Actor, AuditLog
from api.core.auth import CurrentUser
from api.core.config import Settings
from api.core.request_context import get_request_id
from api.mcp.auth import McpAccessToken
from api.roles.api import ApiRuntime


@dataclass(frozen=True)
class McpProcess:
    """This api process's services for the tools, as the MCP router's lifespan hands them over."""

    runtime: ApiRuntime
    audit_log: AuditLog
    settings: Settings


@dataclass(frozen=True)
class McpCaller:
    """The caller of one MCP request: the user its token resolved to, the process serving it and the request's id."""

    user: CurrentUser
    process: McpProcess
    request_id: str

    @classmethod
    def current(cls, ctx: Context[McpProcess, Any]) -> McpCaller:
        """The caller of the request being served; fails closed when /mcp's auth step resolved none."""
        token = McpAccessToken.current()
        if token is None:
            raise RuntimeError("An MCP tool ran without the caller /mcp resolves")
        return cls(
            user=token.caller,
            process=ctx.request_context.lifespan_context,
            request_id=get_request_id(),
        )

    def actor(self) -> Actor:
        """The caller as the actor of a write, in this request and through its token, as REST's ``actor_of`` makes one."""
        return self.user.actor(self.process.audit_log, self.request_id)


# A tool's caller, filled in before the tool runs and never one of its arguments.
Caller = Annotated[McpCaller, Resolve(McpCaller.current)]

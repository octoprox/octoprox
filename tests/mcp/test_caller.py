# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The caller /mcp resolves: the library's access token names the token by its id for its user, and a tool gets the
caller with this process's services and the request's id, or nothing at all."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any, cast

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from starlette.requests import HTTPConnection
from starlette.testclient import TestClient

from api.core.audit import AuditLog
from api.core.auth import CurrentUser
from api.core.request_context import request_id_var
from api.mcp.auth import PASTED_TOKEN_CLIENT, McpAccessToken, McpTokenBackend
from api.mcp.context import McpCaller, McpProcess
from api.mcp.server import build_server
from api.models.user import UserRole
from tests.conftest import api_runtime, on_app_loop
from tests.mcp.conftest import issue_token

ASSISTANT = CurrentUser(
    id="user-1",
    username="assistant",
    role=UserRole.VIEWER,
    auth_method="token",
    token_id="token-1",
    token_name="claude",
    mcp_only=True,
)


def _context(process: object) -> Any:
    """A tool's context as far as the caller reads it: the server lifespan's process."""
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=process))


class TestAccessToken:
    def test_it_names_the_token_by_id_for_its_user(
        self, async_client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        secret = issue_token(async_client, auth_headers, "viewer")
        backend = McpTokenBackend(
            api_runtime(async_client).session_factory, app_sign_in=False, resource_metadata=None
        )
        conn = HTTPConnection(
            {
                "type": "http",
                "app": async_client.app,
                "method": "POST",
                "path": "/mcp",
                "headers": [(b"authorization", f"Bearer {secret}".encode())],
            }
        )

        resolved = on_app_loop(async_client, backend.authenticate, conn)

        assert resolved is not None
        token = resolved[1].access_token
        assert isinstance(token, McpAccessToken)
        assert (token.token, token.subject, token.client_id) == (
            token.caller.token_id,
            token.caller.id,
            PASTED_TOKEN_CLIENT,
        )
        assert (token.caller.role, token.caller.mcp_only) == (UserRole.VIEWER, True)
        assert secret not in repr(token) and secret not in token.model_dump_json()


class TestCurrent:
    def test_a_tool_gets_the_resolved_caller_its_process_and_the_request_id(self) -> None:
        token = McpAccessToken(
            token="token-1",
            client_id=PASTED_TOKEN_CLIENT,
            scopes=[],
            subject="user-1",
            caller=ASSISTANT,
        )
        process = object()
        signed_in = auth_context_var.set(AuthenticatedUser(token))
        named = request_id_var.set("req-1")
        try:
            caller = McpCaller.current(_context(process))
        finally:
            auth_context_var.reset(signed_in)
            request_id_var.reset(named)

        assert caller == McpCaller(
            user=ASSISTANT, process=cast(McpProcess, process), request_id="req-1"
        )

    def test_without_the_caller_resolved_it_fails_closed(self) -> None:
        with pytest.raises(RuntimeError, match="without the caller /mcp resolves"):
            McpCaller.current(_context(object()))


class TestActor:
    def test_a_write_is_the_caller_s_through_its_token_on_the_mcp_channel_in_the_request(
        self,
    ) -> None:
        log = AuditLog()
        caller = McpCaller(
            user=ASSISTANT,
            process=cast(McpProcess, SimpleNamespace(audit_log=log)),
            request_id="req-1",
        )

        actor = caller.actor()

        assert (actor.id, actor.name, actor.request_id) == ("user-1", "assistant", "req-1")
        assert actor.details == {
            "auth_token": "claude",
            "auth_token_id": "token-1",
            "channel": "mcp",
        }


def test_building_a_server_leaves_the_root_logger_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The library runs logging.basicConfig as a server is built: a root logger without a handler keeps none."""
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", logging.WARNING)

    build_server(cast(McpProcess, SimpleNamespace(settings=SimpleNamespace(public_url=""))))

    assert (root.handlers, root.level) == ([], logging.WARNING)

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""``/mcp``: POST only from an allowed Origin, the limits that come before any token lookup, the MCP library's auth
middleware resolving the caller, then its stateless Streamable HTTP transport answering in JSON."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.core.api_tokens import hash_token
from api.core.client_address import client_ip, forwarded_for_of, parse_trusted
from api.core.rate_window import FixedWindow
from api.db.redis import (
    MCP_REFUSED_KEY,
    MCP_REFUSED_TTL_SECONDS,
    MCP_REQUESTS_KEY,
    MCP_REQUESTS_TTL_SECONDS,
)
from api.mcp.auth import McpTokenBackend, bearer_of
from api.mcp.server import build_server
from api.oauth.paths import RESOURCE_METADATA_PATH

if TYPE_CHECKING:
    from api.core.config import Settings
    from api.db.redis import RedisClient
    from api.mcp.context import McpProcess

_WINDOW_SECONDS = 60
# Bearers naming no token, as guesses do, one source address may send a minute before its requests are answered
# without a lookup. A token that exists but is refused never counts: a hosted app's users share its few addresses.
REFUSED_PER_MINUTE = 20


class RequestLimit:
    """What comes before any token lookup: a bearer's requests this minute, and its source's refused tokens.

    A token over its limit, by the window filed under its hash, and until its window ends a source whose bearers kept
    naming no token, are answered without a Postgres read; a request with no bearer goes on to the auth step, which
    challenges it.
    """

    def __init__(self, app: ASGIApp, settings: Settings, redis: RedisClient) -> None:
        self.app = app
        self._redis = redis
        self._requests = FixedWindow(
            MCP_REQUESTS_KEY,
            limit=settings.mcp_requests_per_minute,
            seconds=_WINDOW_SECONDS,
            ttl_seconds=MCP_REQUESTS_TTL_SECONDS,
        )
        self._refused = FixedWindow(
            MCP_REFUSED_KEY,
            limit=REFUSED_PER_MINUTE,
            seconds=_WINDOW_SECONDS,
            ttl_seconds=MCP_REFUSED_TTL_SECONDS,
        )
        self._trusted = parse_trusted(settings.geo_echo_trusted_proxies)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = Headers(scope=scope)
        bearer = bearer_of(headers)
        if bearer is None:
            await self.app(scope, receive, send)
            return
        peer = scope.get("client")
        source = (
            client_ip(peer[0] if peer else None, forwarded_for_of(headers), self._trusted)
            or "unknown"
        )
        retry_after = await self._refused.full(self._redis, source=source)
        if retry_after is not None:
            message = f"Too many refused tokens from this address. Try again in {retry_after} s."
            await _too_many(message, retry_after)(scope, receive, send)
            return
        retry_after = await self._requests.hit(self._redis, token_hash=hash_token(bearer))
        if retry_after is not None:
            message = f"Too many requests from this token: {self._requests.limit} a minute. Try again in {retry_after} s."
            await _too_many(message, retry_after)(scope, receive, send)
            return

        async def counting_refusals(message: Message) -> None:
            # Counted before the 401 goes out, so a Redis error still answers as for any store that does not.
            if (
                message["type"] == "http.response.start"
                and message["status"] == 401
                and McpTokenBackend.counts(scope)
            ):
                await self._refused.hit(self._redis, source=source)
            await send(message)

        await self.app(scope, receive, counting_refusals)


class McpEndpoint:
    """The ASGI app at ``/mcp``; :meth:`serving` runs the server behind it for one lifespan of the api."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._origins = settings.mcp_origins
        # Where apps learn to sign in, named in every 401 while they may.
        self._resource_metadata = (
            f"{settings.mcp_issuer}{RESOURCE_METADATA_PATH}" if settings.mcp_app_sign_in else None
        )
        self._app: ASGIApp | None = None

    @asynccontextmanager
    async def serving(self, process: McpProcess) -> AsyncIterator[None]:
        """Serve ``/mcp`` until the block ends, with a server and session manager of its own: each runs once.

        Host checks are off: the Origin is checked here, and the api answers whatever name it is reached at.
        """
        server = build_server(process)
        transport = server.streamable_http_app(
            json_response=True,
            stateless_http=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        backend = McpTokenBackend(
            process.runtime.session_factory,
            app_sign_in=self._settings.mcp_app_sign_in,
            resource_metadata=self._resource_metadata,
        )
        app = RequestLimit(
            AuthenticationMiddleware(
                AuthContextMiddleware(transport), backend=backend, on_error=backend.refused
            ),
            self._settings,
            process.runtime.redis_client,
        )
        async with server.session_manager.run():
            self._app = app
            try:
                yield
            finally:
                self._app = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Refuse what is not a POST from an allowed Origin or none, then serve it.

        A GET is refused too: on a stateless server the library would hold it open as an event stream.
        """
        if scope["method"] != "POST":
            refusal = JSONResponse(
                {"detail": "Method Not Allowed"}, status_code=405, headers={"Allow": "POST"}
            )
            await refusal(scope, receive, send)
            return
        origin = Headers(scope=scope).get("origin")
        if origin and self._origins is not None and origin.rstrip("/").lower() not in self._origins:
            detail = "This origin may not call /mcp: add it to OCTOPROX_CORS_ORIGINS"
            await JSONResponse({"detail": detail}, status_code=403)(scope, receive, send)
            return
        # The lifespan serves before the app takes requests.
        assert self._app is not None
        await self._app(scope, receive, send)


def _too_many(message: str, retry_after: int) -> JSONResponse:
    """429 with Retry-After and a JSON-RPC error (id null), whose message MCP clients show."""
    body = {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": message}}
    return JSONResponse(body, status_code=429, headers={"Retry-After": str(retry_after)})

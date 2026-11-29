# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""AI assistant access on api processes: ``/mcp`` with the lifespan that serves it, app sign-in's endpoints while AI apps
may sign in, and JSON 404s for the paths around them.

``api.mcp`` is imported only while ``OCTOPROX_MCP_ENABLED`` is on, and the stubs answer whatever is off, so the web UI's
catch-all never answers app sign-in or a ``/.well-known`` path.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from starlette.requests import Request
from starlette.routing import Route

from api.oauth.paths import OAUTH_PATHS
from api.routes.common import api_runtime_of, audit_log_of, settings_of

if TYPE_CHECKING:
    from api.core.config import Settings


def mcp_router(settings: Settings) -> APIRouter:
    """``/mcp`` and its lifespan while MCP is on, a JSON 404 there while off; app sign-in's endpoints while AI apps may
    sign in, JSON 404s there otherwise; and a JSON 404 for any other ``/.well-known`` path."""
    if settings.mcp_enabled:
        from api.mcp.context import McpProcess
        from api.mcp.endpoint import McpEndpoint

        endpoint = McpEndpoint(settings)
        sign_in = None
        if settings.mcp_app_sign_in:
            from api.mcp.oauth.routes import OAuthEndpoints

            sign_in = OAuthEndpoints(settings)

        @asynccontextmanager
        async def serving(app: FastAPI) -> AsyncIterator[None]:
            # Inside the app's own lifespan, once its node started; the accessors read only the request's app.
            started = Request({"type": "http", "app": app})
            process = McpProcess(
                api_runtime_of(started), audit_log_of(started), settings_of(started)
            )
            async with AsyncExitStack() as stack:
                await stack.enter_async_context(endpoint.serving(process))
                if sign_in is not None:
                    await stack.enter_async_context(sign_in.serving(process))
                yield

        router = APIRouter(lifespan=serving)
        router.routes.append(Route("/mcp", endpoint, include_in_schema=False))
        if sign_in is not None:
            router.routes.extend(sign_in.routes())
    else:
        router = APIRouter()
        router.add_api_route(
            "/mcp",
            _not_found("MCP is turned off on this install"),
            methods=["GET", "POST", "DELETE"],
            include_in_schema=False,
        )
    if not settings.mcp_app_sign_in:
        for path in OAUTH_PATHS:
            router.add_api_route(
                path,
                _not_found("App sign-in is off on this install"),
                methods=["GET", "POST"],
                include_in_schema=False,
            )
    router.add_api_route(
        "/.well-known/{path:path}",
        _not_found("Not Found"),
        methods=["GET", "POST"],
        include_in_schema=False,
    )
    return router


def _not_found(detail: str) -> Callable[[], Awaitable[JSONResponse]]:
    """An endpoint answering a JSON 404 with ``detail``."""

    async def answer() -> JSONResponse:
        return JSONResponse({"detail": detail}, status_code=404)

    return answer

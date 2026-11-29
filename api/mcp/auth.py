# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Who calls /mcp: the caller resolved once per request inside the MCP library's auth middleware, as REST resolves one."""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog
from fastapi import HTTPException
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.authentication import AuthCredentials, AuthenticationBackend, AuthenticationError
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse

from api.core.api_tokens import looks_like_token
from api.core.auth import MCP_ONLY_REFUSAL, CurrentUser, UnknownTokenError, user_from_api_token

if TYPE_CHECKING:
    from starlette.datastructures import Headers
    from starlette.types import Scope

    from api.db.session import SessionFactory

# The client a pasted token stands for in the library's access token.
PASTED_TOKEN_CLIENT = "octoprox-token"


class McpAccessToken(AccessToken):
    """The library's access token for a caller Octoprox resolved: the token's id, never its secret, for the user."""

    caller: CurrentUser

    @classmethod
    def current(cls) -> McpAccessToken | None:
        """The access token of the request being served; None when /mcp's auth step resolved no caller."""
        token = get_access_token()
        return token if isinstance(token, cls) else None


class TokenRefusedError(AuthenticationError):
    """Why /mcp refused a bearer, and whether the bearer names a token that exists."""

    def __init__(self, reason: str, *, known: bool) -> None:
        super().__init__(reason)
        self.known = known


class NoBearerError(AuthenticationError):
    """A request to /mcp with no bearer at all, as a client sends before it knows it must authenticate."""


class McpTokenBackend(AuthenticationBackend):
    """Resolves the bearer with ``user_from_api_token`` at /mcp, the request's first-use audit and last-use stamp included.

    An app's connection is taken while ``app_sign_in`` is on; every 401 names ``resource_metadata``, where apps learn
    to sign in, when it is given.
    """

    def __init__(
        self, sessions: SessionFactory, *, app_sign_in: bool, resource_metadata: str | None
    ) -> None:
        self._sessions = sessions
        self._app_sign_in = app_sign_in
        self._resource_metadata = resource_metadata

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, AuthenticatedUser]:
        """The caller of a request with an MCP-only token; refused with why for any other bearer, and for none."""
        bearer = bearer_of(conn.headers)
        if bearer is None:
            raise NoBearerError
        if not looks_like_token(bearer):
            # A session JWT: no lookup can make it an MCP-only token, and it names no token.
            raise TokenRefusedError(MCP_ONLY_REFUSAL, known=False)
        try:
            async with self._sessions() as session:
                caller = await user_from_api_token(
                    Request(conn.scope), session, bearer, at_mcp=True, app_sign_in=self._app_sign_in
                )
        except HTTPException as refused:
            raise TokenRefusedError(
                str(refused.detail), known=not isinstance(refused, UnknownTokenError)
            ) from None
        assert caller.token_id is not None  # a token caller always names its token
        # From here on every log line for this request names the actor, as get_current_user does for REST.
        structlog.contextvars.bind_contextvars(
            user_id=caller.id, username=caller.username, channel="mcp"
        )
        token = McpAccessToken(
            token=caller.token_id,
            client_id=PASTED_TOKEN_CLIENT,
            scopes=[],
            subject=caller.id,
            caller=caller,
        )
        return AuthCredentials([]), AuthenticatedUser(token)

    def refused(self, conn: HTTPConnection, exc: AuthenticationError) -> JSONResponse:
        """The answer to a request this backend refused (``on_error``): 401 with the reason, or only a challenge with no
        bearer; whether the bearer named a token that exists is kept in the request's state for :meth:`counts`."""
        conn.state.known_token = isinstance(exc, TokenRefusedError) and exc.known
        if isinstance(exc, NoBearerError):
            return authentication_required(self._resource_metadata)
        return unauthorized(str(exc), self._resource_metadata)

    @staticmethod
    def counts(scope: Scope) -> bool:
        """Whether the 401 this backend answered a request with counts against its source: only for a bearer naming no
        token, as a guessed or revoked one does, never for a token that exists but may not call."""
        return not getattr(HTTPConnection(scope).state, "known_token", False)


def bearer_of(headers: Headers) -> str | None:
    """The bearer token a request carries, or None when it carries none."""
    scheme, _, bearer = headers.get("authorization", "").partition(" ")
    bearer = bearer.strip()
    return bearer if scheme.lower() == "bearer" and bearer else None


def unauthorized(description: str, resource_metadata: str | None) -> JSONResponse:
    """401 in the MCP library's own shape and challenge, saying why, and naming ``resource_metadata`` (RFC 9728) while
    apps may sign in, which is how an app learns to."""
    challenge = f'Bearer error="invalid_token", error_description="{description}"'
    if resource_metadata is not None:
        challenge += f', resource_metadata="{resource_metadata}"'
    return JSONResponse(
        {"error": "invalid_token", "error_description": description},
        status_code=401,
        headers={"WWW-Authenticate": challenge},
    )


def authentication_required(resource_metadata: str | None) -> JSONResponse:
    """401 for a request with no bearer: a challenge with no error (RFC 6750 section 3.1), naming ``resource_metadata``
    while apps may sign in, and the message REST gives."""
    challenge = (
        "Bearer" if resource_metadata is None else f'Bearer resource_metadata="{resource_metadata}"'
    )
    return JSONResponse(
        {"detail": "Authentication required"},
        status_code=401,
        headers={"WWW-Authenticate": challenge},
    )

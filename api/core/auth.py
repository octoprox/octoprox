# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Authentication middleware and dependencies for Octoprox."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any, Literal

import structlog
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from api.core import utc_now
from api.core.api_tokens import hash_token, looks_like_token
from api.core.audit import Actor, AuditLog
from api.core.config import settings
from api.core.session_tokens import verify_jwt
from api.db.auth_repository import ApiTokenRepository
from api.db.session import get_db
from api.models.mcp import CallerSummary
from api.models.user import UserRole
from api.routes.common import audit_log_of
from api.services.errors import ForbiddenError

# A token's last use is stamped at most this often, so a busy script does
# not turn every call into a write.
_LAST_USED_GRANULARITY = timedelta(minutes=1)
# Why /mcp refuses a bearer that is no MCP-only token.
MCP_ONLY_REFUSAL = "Use a token made for AI assistants (MCP only)"
# Why /mcp refuses an app's connection while app sign-in is off.
APP_SIGN_IN_OFF = "App sign-in is off on this install; use a token made for AI assistants (MCP only)"

# Bearer token - auto_error=False so we can provide custom error messages
security = HTTPBearer(auto_error=False)

SecurityDep = Annotated[HTTPAuthorizationCredentials | None, Depends(security)]


@dataclass
class CurrentUser:
    """Represents the currently authenticated user."""

    id: str
    username: str
    role: UserRole
    # How the caller proved who they are: a session JWT (the UI, or a
    # script that logged in with a password) or a personal access token.
    auth_method: Literal["jwt", "token"] = "jwt"
    # The personal access token the caller authenticated with; None for a session JWT.
    token_id: str | None = None
    token_name: str | None = None
    # That token is made for AI assistants: the caller came through /mcp.
    mcp_only: bool = False

    def require_session(self, action: str) -> None:
        """Refuse an API-token caller a change to how a human gets in.

        A personal access token proves only possession of the token. It may do
        what the user's role allows, but not set a password, mint a token or
        issue a set-password link: a token leaked from a CI log must not be
        able to create a way in that outlives its own revocation. A session
        JWT (UI, or a script that logged in with a password) proves the person.
        """
        if self.auth_method == "token":
            raise ForbiddenError(f"Sign in to the UI or with a password to {action}")

    def summary(self) -> CallerSummary:
        """Who the caller is, as an MCP answer names them: no ids."""
        return CallerSummary(username=self.username, role=self.role, token=self.token_name)

    def actor(self, log: AuditLog, request_id: str | None) -> Actor:
        """The caller as the actor of a request's changes: each entry names the token it came with, and the ``mcp``
        channel for a token made for AI assistants, which works only at /mcp."""
        details: dict[str, Any] = {}
        if self.auth_method == "token":
            details = {"auth_token": self.token_name, "auth_token_id": self.token_id}
            if self.mcp_only:
                details["channel"] = "mcp"
        return log.actor(self.id, self.username, request_id, details=details)


DbDep = Annotated[AsyncSession, Depends(get_db)]


class UnknownTokenError(HTTPException):
    """The 401 for a bearer that names no token at all, as a guessed or revoked one does; REST answers it as any 401."""

    def __init__(self) -> None:
        super().__init__(status_code=401, detail="Invalid or expired token", headers={"WWW-Authenticate": "Bearer"})


async def user_from_api_token(
    request: Request, session: AsyncSession, bearer: str, *, at_mcp: bool = False, app_sign_in: bool = False
) -> CurrentUser:
    """Resolve a personal access token to its user as the user is right now, read with the token in one statement.

    Nothing is cached, so revoking the token, disabling the user or changing their role applies on the next call; an
    MCP-only token works only ``at_mcp``, where no other token does, and an app's connection only while ``app_sign_in``
    is on.
    """
    tokens = ApiTokenRepository(session)
    found = await tokens.get_with_user(hash_token(bearer))
    if found is None:
        raise UnknownTokenError()
    if found[0].expired:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token, user = found
    if not user.is_active:
        raise HTTPException(
            status_code=401,
            detail="Account is disabled",
            headers={"WWW-Authenticate": "Bearer"},
        )
    # Refused before the stamp, so a token used in the wrong place shows no use.
    if token.mcp_only != at_mcp:
        if at_mcp:
            raise HTTPException(status_code=401, detail=MCP_ONLY_REFUSAL, headers={"WWW-Authenticate": "Bearer"})
        raise HTTPException(status_code=403, detail="This token is for AI assistants and works only at /mcp")
    if token.is_app_grant and not app_sign_in:
        raise HTTPException(status_code=401, detail=APP_SIGN_IN_OFF, headers={"WWW-Authenticate": "Bearer"})
    now = utc_now()
    first = False
    if token.last_used_at is None:
        first = await tokens.touch_first_use(token.id, now)
    elif now - token.last_used_at >= _LAST_USED_GRANULARITY:
        await tokens.touch_last_used(token.id, now, _LAST_USED_GRANULARITY)
    # Committed before the endpoint runs: the request's connection goes back
    # to the pool, a stamp holds the token's row this briefly, and a call
    # refused further on keeps its stamp. The first use's hook records in a
    # transaction of its own, so it comes after.
    await session.commit()
    if first:
        await audit_log_of(request).token_first_used(request, token, user)
    return CurrentUser(
        id=user.id,
        username=user.username,
        role=user.role,
        auth_method="token",
        token_id=token.id,
        token_name=token.name,
        mcp_only=token.mcp_only,
    )


async def get_current_user(
    request: Request,
    credentials: SecurityDep,
    session: DbDep,
) -> CurrentUser:
    """Get the current authenticated user from the bearer token.

    The bearer is either a session JWT or a personal access token (which
    starts with ``octo_``, see api.core.api_tokens).

    Returns:
        CurrentUser with id, username, and role.

    Raises:
        HTTPException: If token is invalid or missing.
    """
    if not credentials:
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if looks_like_token(credentials.credentials):
        user = await user_from_api_token(request, session, credentials.credentials)
    else:
        payload = verify_jwt(credentials.credentials, settings.jwt_secret)
        if not payload:
            raise HTTPException(
                status_code=401,
                detail="Invalid or expired token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        user = CurrentUser(
            id=payload.get("user_id", ""),
            username=payload.get("sub", ""),
            role=UserRole(payload.get("role", "viewer")),
        )
    # From here on every log line for this request names the actor. The
    # request middleware clears these at the end of the request.
    structlog.contextvars.bind_contextvars(user_id=user.id, username=user.username)
    return user


# Type alias for the current user dependency
CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]


async def require_auth(user: CurrentUserDep) -> CurrentUser:
    """Dependency that requires authentication. Use on router-level dependencies."""
    return user


def _require_role(*allowed_roles: UserRole):  # type: ignore[no-untyped-def]
    """Factory that creates a dependency requiring specific roles."""

    async def _check_role(user: CurrentUserDep) -> CurrentUser:
        if user.role not in allowed_roles:
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        return user

    return _check_role


# Convenience dependencies
require_admin = _require_role(UserRole.ADMIN)
require_editor = _require_role(UserRole.ADMIN, UserRole.EDITOR)

# Typed dependency aliases for use in endpoint signatures
RequireAdminDep = Annotated[CurrentUser, Depends(require_admin)]
RequireEditorDep = Annotated[CurrentUser, Depends(require_editor)]

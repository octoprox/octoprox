# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""App connections: the MCP-only token row an approved app sign-in grants, its rotating refresh token, and its end.

Every connection that ends on its own (a reused refresh token or code, a reconnect replacing it, a disabled account) is
told to the token-revoked hook through the system actor the caller hands in, once per row removed.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from api.core import utc_now
from api.core.api_tokens import (
    DISPLAY_PREFIX_LENGTH,
    generate_refresh_token,
    generate_token,
    hash_token,
    rotated_pair,
)
from api.db.auth_repository import ApiTokenRepository, OAuthClientRepository
from api.db.repository import UserRepository
from api.models.auth import ApiToken
from api.models.oauth import IssuedGrant
from api.services.errors import ForbiddenError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from api.core.audit import Actor
    from api.db.session import SessionFactory
    from api.models.oauth import CodeGrant

logger = structlog.get_logger()

# The one scope a connection holds: every tool its person's role allows.
APP_SCOPE = "mcp"
# A connection's access token works this long; its refresh token, this long after its last use.
ACCESS_TOKEN_LIFETIME = timedelta(hours=1)
REFRESH_TOKEN_LIFETIME = timedelta(days=30)
# Within this long of a refresh, the refresh token it replaced gives the same new pair again, so an app that lost the
# answer or raced itself stays connected; later, it means the token leaked, and the connection ends.
REFRESH_GRACE = timedelta(seconds=60)
# Who ends a connection on its own, as the token-revoked hook is told.
APP_SIGN_IN_ACTOR = "app sign-in"


class AppGrantService:
    """Grants, refreshes and ends app connections; the secrets exist only in the answers it gives the app."""

    def __init__(self, session_factory: SessionFactory, *, key: bytes) -> None:
        self._session_factory = session_factory
        # What refresh tokens rotate under (rotation_key of the install's jwt_secret).
        self._key = key

    async def issue(self, grant: CodeGrant, actor: Actor, system: Actor) -> IssuedGrant:
        """The connection an approved sign-in grants its app, replacing the user's earlier one with that app; refused
        (ForbiddenError) once the approving account is disabled."""
        access, access_hash, prefix = generate_token()
        refresh, refresh_hash = generate_refresh_token()
        now = utc_now()
        token = ApiToken(
            user_id=grant.user_id,
            name=grant.client_name,
            token_hash=access_hash,
            token_prefix=prefix,
            created_by=grant.username,
            expires_at=now + ACCESS_TOKEN_LIFETIME,
            created_at=now,
            mcp_only=True,
            oauth_client_id=grant.client_id,
            resource=grant.resource,
            refresh_token_hash=refresh_hash,
            refresh_expires_at=now + REFRESH_TOKEN_LIFETIME,
        )
        async with self._session_factory() as session:
            user = await UserRepository(session).get_by_id(grant.user_id)
            if user is None or not user.is_active or user.is_service:
                raise ForbiddenError(
                    "The account that approved this sign-in can no longer connect apps"
                )
            tokens = ApiTokenRepository(session)
            for replaced in await tokens.delete_grants(grant.user_id, grant.client_id):
                await system.token_revoked(session, replaced)
            await tokens.create(token)
            await OAuthClientRepository(session).mark_granted(grant.client_id, now)
            await actor.token_issued(session, token)
            await session.commit()
        logger.info(
            "App connected", user_id=grant.user_id, token_id=token.id, client_id=grant.client_id
        )
        return IssuedGrant(token=token, access_secret=access, refresh_secret=refresh)

    async def find_refresh(self, secret: str) -> ApiToken | None:
        """The connection holding this refresh token, or holding the one it replaced; None when none does."""
        async with self._session_factory() as session:
            found = await ApiTokenRepository(session).get_grant_by_refresh(hash_token(secret))
        return found[0] if found else None

    async def rotate(self, secret: str, resource: str, system: Actor) -> IssuedGrant | None:
        """The pair a refresh token rotates to, swapped in once and given again within the grace window; None when no
        connection holds the token.

        Reuse past the window or a disabled account ends the connection, and one granted for another ``resource`` (the
        public URL changed) is refused, each with a ForbiddenError saying why.
        """
        presented = hash_token(secret)
        access, refresh = rotated_pair(self._key, secret)
        async with self._session_factory() as session:
            tokens = ApiTokenRepository(session)
            found = await tokens.get_grant_by_refresh(presented)
            if found is None:
                return None
            token, user = found
            if not user.is_active:
                await self._end(session, tokens, token, system, "account disabled")
                raise ForbiddenError("The account this app signed in as is disabled")
            if token.resource != resource:
                raise ForbiddenError(
                    "Octoprox's public URL changed since this app signed in; connect it again"
                )
            now = utc_now()
            if token.refresh_token_hash == presented:
                rotated = token.model_copy(
                    update={
                        "token_hash": hash_token(access),
                        "token_prefix": access[:DISPLAY_PREFIX_LENGTH],
                        "expires_at": now + ACCESS_TOKEN_LIFETIME,
                        "refresh_token_hash": hash_token(refresh),
                        "previous_refresh_token_hash": presented,
                        "refresh_expires_at": now + REFRESH_TOKEN_LIFETIME,
                    }
                )
                if await tokens.rotate(rotated, presented):
                    await session.commit()
                    return IssuedGrant(token=rotated, access_secret=access, refresh_secret=refresh)
                # Another refresh with this token swapped first, to this same pair: read the row it left.
                found = await tokens.get_grant_by_refresh(presented)
                if found is None:
                    return None
                token = found[0]
            if (
                token.previous_refresh_token_hash == presented
                and _rotated_since(token, now) < REFRESH_GRACE
            ):
                return IssuedGrant(token=token, access_secret=access, refresh_secret=refresh)
            await self._end(session, tokens, token, system, "refresh token reused")
        raise ForbiddenError(
            "This refresh token was used before, so the app was disconnected; connect it again"
        )

    async def find_access(self, secret: str) -> ApiToken | None:
        """The connection whose access token this is, expired or not; None for any other token."""
        async with self._session_factory() as session:
            return await ApiTokenRepository(session).get_grant(hash_token(secret))

    async def revoke(self, token_id: str, system: Actor) -> None:
        """End one connection, as its app asks; nothing when it is gone already."""
        async with self._session_factory() as session:
            tokens = ApiTokenRepository(session)
            removed = await tokens.delete_grant(token_id)
            if removed is not None:
                await system.token_revoked(session, removed)
                await session.commit()
                logger.info(
                    "App disconnected by the app", user_id=removed.user_id, token_id=removed.id
                )

    async def disconnect(self, user_id: str, client_id: str, system: Actor) -> None:
        """End a user's connections of one app, as a replayed code does."""
        async with self._session_factory() as session:
            removed = await ApiTokenRepository(session).delete_grants(user_id, client_id)
            for token in removed:
                await system.token_revoked(session, token)
            await session.commit()
        if removed:
            logger.warning(
                "App disconnected: its sign-in code was used twice",
                user_id=user_id,
                client_id=client_id,
            )

    async def _end(
        self,
        session: AsyncSession,
        tokens: ApiTokenRepository,
        token: ApiToken,
        system: Actor,
        reason: str,
    ) -> None:
        """Delete one connection in ``session`` and commit, told to the hook once if it was still there."""
        removed = await tokens.delete_grant(token.id)
        if removed is not None:
            await system.token_revoked(session, removed)
            logger.warning(
                "App disconnected", reason=reason, user_id=removed.user_id, token_id=removed.id
            )
        await session.commit()


def _rotated_since(token: ApiToken, now: datetime) -> timedelta:
    """How long ago the connection's pair was swapped in: its access token is good for an hour from then."""
    assert token.expires_at is not None  # an app connection's access token always expires
    return now - (token.expires_at - ACCESS_TOKEN_LIFETIME)

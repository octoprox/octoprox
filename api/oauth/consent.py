# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""App sign-in's consent round trip: a sign-in parked for the person, their answer, and the one-time code it hands the
app, kept in Redis so any api may serve each step, as the identity providers' sign-in does (``api.sso``)."""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import TYPE_CHECKING

import structlog

from api.db.redis import MCP_CODE_KEY, MCP_CONSENT_KEY, MCP_SPENT_CODE_KEY
from api.db.repository import UserRepository
from api.models.oauth import CodeGrant, ConsentRedirect, ConsentRequest, ConsentView
from api.oauth.grants import REFRESH_TOKEN_LIFETIME
from api.services.errors import ForbiddenError, NotFoundError

if TYPE_CHECKING:
    from api.db.redis import RedisClient
    from api.db.session import SessionFactory
    from api.models.oauth import ConsentDecision
    from api.models.user import User

logger = structlog.get_logger()

# The consent cookie: a random nonce set on the browser that started a sign-in, whose hash is parked with it, so only
# that browser answers it and a forwarded consent link is refused. Sent to the consent API alone.
CONSENT_COOKIE = "octoprox_oauth_request"
CONSENT_COOKIE_PATH = "/api/v1/oauth"
# How long a sign-in waits for the person's answer, and its cookie with it.
CONSENT_SECONDS = 600
# How long an app has to trade its code for tokens; a spent code's grant is kept as long, so a second try disconnects
# the app.
CODE_SECONDS = 120

_GONE = "This sign-in has expired or was answered already; start it again from the app"


class ConsentService:
    """Parks app sign-ins for the person's answer, and hands the app a one-time code for an approval; it never sees a
    token."""

    def __init__(self, session_factory: SessionFactory, redis: RedisClient, *, issuer: str) -> None:
        self._session_factory = session_factory
        self._redis = redis
        self._issuer = issuer

    async def park(self, request: ConsentRequest) -> str:
        """Park a sign-in for the person's answer; the request id the consent page is opened with."""
        request_id = secrets.token_urlsafe(32)
        await self._redis.client.set(
            MCP_CONSENT_KEY.format(request_id=request_id),
            request.model_dump_json(),
            ex=CONSENT_SECONDS,
        )
        return request_id

    async def view(self, request_id: str, nonce: str | None, user_id: str) -> ConsentView:
        """The waiting sign-in as the consent page shows it to the user signing in, from the browser that started it."""
        request = await self._pending(request_id, nonce)
        return ConsentView.of(request, await self._signing_in(user_id), REFRESH_TOKEN_LIFETIME.days)

    async def decide(
        self, request_id: str, nonce: str | None, decision: ConsentDecision, user_id: str
    ) -> ConsentRedirect:
        """Answer a waiting sign-in once, from the browser that started it: back to the app with a one-time code for
        the user, or with access_denied."""
        request = await self._pending(request_id, nonce)
        user = await self._signing_in(user_id)
        if await self._redis.client.getdel(MCP_CONSENT_KEY.format(request_id=request_id)) is None:
            raise NotFoundError(_GONE)
        if not decision.approve:
            logger.info("App sign-in declined", client_id=request.client_id, user_id=user.id)
            return ConsentRedirect(redirect_url=request.answer(self._issuer, error="access_denied"))
        code = secrets.token_urlsafe(32)
        grant = CodeGrant.of(request, user, expires_at=time.time() + CODE_SECONDS)
        await self._redis.client.set(
            MCP_CODE_KEY.format(digest=_digest(code)), grant.model_dump_json(), ex=CODE_SECONDS
        )
        logger.info("App sign-in approved", client_id=request.client_id, user_id=user.id)
        return ConsentRedirect(redirect_url=request.answer(self._issuer, code=code))

    async def take_code(self, code: str) -> CodeGrant | None:
        """The grant behind a one-time code, once; None when the code is unknown or expired.

        A code taken already comes back ``replayed``, from its spent record, for :data:`CODE_SECONDS` after its take.
        """
        digest = _digest(code)
        raw = await self._redis.client.getdel(MCP_CODE_KEY.format(digest=digest))
        if raw is not None:
            await self._redis.client.set(
                MCP_SPENT_CODE_KEY.format(digest=digest), raw, ex=CODE_SECONDS
            )
            return CodeGrant.model_validate_json(raw)
        spent = await self._redis.client.get(MCP_SPENT_CODE_KEY.format(digest=digest))
        if spent is None:
            return None
        return CodeGrant.model_validate_json(spent).model_copy(update={"replayed": True})

    async def _pending(self, request_id: str, nonce: str | None) -> ConsentRequest:
        """The sign-in waiting under ``request_id``, if the browser asking started it."""
        raw = await self._redis.client.get(MCP_CONSENT_KEY.format(request_id=request_id))
        if raw is None:
            raise NotFoundError(_GONE)
        request = ConsentRequest.model_validate_json(raw)
        if not request.started_by(nonce):
            raise ForbiddenError(
                "This sign-in started in another browser; start it again from the app in this one"
            )
        return request

    async def _signing_in(self, user_id: str) -> User:
        """The user answering, read now: an active person, since a service account or a disabled one connects no app."""
        async with self._session_factory() as session:
            user = await UserRepository(session).get_by_id(user_id)
        if user is None or not user.is_active or user.is_service:
            raise ForbiddenError("Only an active person's account can connect an app")
        return user


def _digest(code: str) -> str:
    """What a code's grant is filed under: a digest of the code, never the code."""
    return hashlib.sha256(code.encode("utf-8")).hexdigest()

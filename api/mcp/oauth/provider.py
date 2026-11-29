# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Octoprox as the MCP library's OAuth authorization server provider: the library's handlers ask it about apps, sign-ins,
codes and tokens, and it answers from ``api.oauth``. It is never handed to the MCP server, which would mount the
library's own routes and refuse an http issuer; ``/mcp`` resolves its callers itself."""

from __future__ import annotations

from datetime import UTC
from typing import TYPE_CHECKING

import structlog
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl, Field

from api.core.request_context import get_request_id
from api.mcp.oauth.clients import AppClient
from api.models.oauth import CLIENT_NAME_CHARS, CodeGrant, ConsentRequest, IssuedGrant, OAuthClient
from api.oauth.documents import ClientDocumentError
from api.oauth.grants import APP_SCOPE, APP_SIGN_IN_ACTOR
from api.oauth.paths import CONSENT_PAGE_PATH
from api.services.errors import ForbiddenError

if TYPE_CHECKING:
    from api.core.audit import Actor, AuditLog
    from api.mcp.oauth.clients import ClientDirectory
    from api.oauth.consent import ConsentService
    from api.oauth.grants import AppGrantService

logger = structlog.get_logger()


class AppCode(AuthorizationCode):
    """A one-time code as the library checks it, with the grant it stands for."""

    grant: CodeGrant


class AppRefresh(RefreshToken):
    """A refresh token as the library checks it: ``token`` names the connection, and the secret stays out of its repr."""

    secret: str = Field(repr=False)


class OctoproxAuthorizationServer(
    OAuthAuthorizationServerProvider[AppCode, AppRefresh, AccessToken]
):
    """Answers the library's OAuth handlers for app sign-in from the client directory, consent and app connections.

    The library gives it no request, so a sign-in starts only from :meth:`for_browser`, bound to one browser.
    """

    def __init__(
        self,
        clients: ClientDirectory,
        consent: ConsentService,
        grants: AppGrantService,
        audit_log: AuditLog,
        *,
        issuer: str,
    ) -> None:
        self._clients = clients
        self._consent = consent
        self._grants = grants
        self._audit_log = audit_log
        self._issuer = issuer
        self._resource = f"{issuer}/mcp"

    def for_browser(self, nonce: str) -> BrowserSignIn:
        """This server for one browser's sign-in, parked under ``nonce``'s hash."""
        return BrowserSignIn(
            self._clients,
            self._consent,
            self._grants,
            self._audit_log,
            issuer=self._issuer,
            nonce=nonce,
        )

    # --- Apps --------------------------------------------------------------------------------------

    async def get_client(self, client_id: str) -> AppClient | None:
        try:
            return await self._clients.get(client_id)
        except ClientDocumentError as exc:
            self._lookup_failed(str(exc))
            return None

    def _lookup_failed(self, reason: str) -> None:
        """A client lookup failed for ``reason``: nothing to keep here, while a browser's sign-in keeps it."""

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # Public whatever it asked: the registration route asked for none, and this is what the library echoes.
        client_info.token_endpoint_auth_method = "none"
        client_info.client_secret = None
        client_info.client_secret_expires_at = None
        await self._clients.register(
            OAuthClient(
                id=client_info.client_id,
                client_name=client_info.client_name or "Unnamed app",
                redirect_uris=[str(uri) for uri in client_info.redirect_uris or []],
                software_id=client_info.software_id,
                software_version=client_info.software_version,
            )
        )
        logger.info(
            "App registered for app sign-in",
            client_id=client_info.client_id,
            name=client_info.client_name,
        )

    # --- Sign-in ------------------------------------------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        raise AuthorizeError("server_error", "A sign-in starts only from a browser")

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AppCode | None:
        grant = await self._consent.take_code(authorization_code)
        if grant is None:
            return None
        if grant.replayed:
            await self._grants.disconnect(grant.user_id, grant.client_id, self._system())
            return None
        return AppCode(
            code=authorization_code,
            scopes=[APP_SCOPE],
            expires_at=grant.expires_at,
            client_id=grant.client_id,
            code_challenge=grant.code_challenge,
            redirect_uri=AnyUrl(grant.redirect_uri),
            redirect_uri_provided_explicitly=grant.redirect_uri_provided_explicitly,
            resource=grant.resource,
            subject=grant.user_id,
            grant=grant,
        )

    # --- Tokens -------------------------------------------------------------------------------------

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AppCode
    ) -> OAuthToken:
        grant = authorization_code.grant
        actor = self._audit_log.actor(grant.user_id, grant.username, get_request_id())
        try:
            issued = await self._grants.issue(grant, actor, self._system())
        except ForbiddenError as exc:
            raise TokenError("invalid_grant", str(exc)) from None
        return _answer(issued)

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> AppRefresh | None:
        token = await self._grants.find_refresh(refresh_token)
        if token is None or token.oauth_client_id is None or token.refresh_expires_at is None:
            return None
        return AppRefresh(
            token=token.id,
            client_id=token.oauth_client_id,
            scopes=[APP_SCOPE],
            expires_at=int(token.refresh_expires_at.replace(tzinfo=UTC).timestamp()),
            resource=token.resource,
            subject=token.user_id,
            secret=refresh_token,
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: AppRefresh, scopes: list[str]
    ) -> OAuthToken:
        try:
            issued = await self._grants.rotate(refresh_token.secret, self._resource, self._system())
        except ForbiddenError as exc:
            raise TokenError("invalid_grant", str(exc)) from None
        if issued is None:
            raise TokenError("invalid_grant", "refresh token does not exist")
        return _answer(issued)

    async def load_access_token(self, token: str) -> AccessToken | None:
        """An app connection's access token, for revocation alone: /mcp resolves its callers itself. ``token`` of the
        answer names the connection, never the secret."""
        found = await self._grants.find_access(token)
        if found is None or found.oauth_client_id is None:
            return None
        return AccessToken(
            token=found.id,
            client_id=found.oauth_client_id,
            scopes=[APP_SCOPE],
            subject=found.user_id,
        )

    async def revoke_token(self, token: AccessToken | AppRefresh) -> None:
        await self._grants.revoke(token.token, self._system())

    def _system(self) -> Actor:
        """Who ends a connection on its own, in the request being served."""
        return self._audit_log.actor(None, APP_SIGN_IN_ACTOR, get_request_id())


class BrowserSignIn(OctoproxAuthorizationServer):
    """The server bound to one browser's sign-in: the nonce its consent cookie holds, the consent page the sign-in was
    parked for, and why a client lookup failed, for the authorize endpoint's error page."""

    def __init__(
        self,
        clients: ClientDirectory,
        consent: ConsentService,
        grants: AppGrantService,
        audit_log: AuditLog,
        *,
        issuer: str,
        nonce: str,
    ) -> None:
        super().__init__(clients, consent, grants, audit_log, issuer=issuer)
        self._nonce = nonce
        self.parked: str | None = None
        self.refusal: str | None = None

    def _lookup_failed(self, reason: str) -> None:
        self.refusal = reason

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        """Park the sign-in for the person's answer and send the browser to the consent page."""
        resource = params.resource.rstrip("/") if params.resource else self._resource
        if resource not in (self._resource, self._issuer):
            raise AuthorizeError(
                "invalid_target", f"This server signs apps in for {self._resource} only"
            )
        request = ConsentRequest(
            client_id=client.client_id,
            client_name=(client.client_name or client.client_id)[:CLIENT_NAME_CHARS],
            client_host=client.host if isinstance(client, AppClient) else None,
            redirect_uri=str(params.redirect_uri),
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            state=params.state,
            code_challenge=params.code_challenge,
            resource=self._resource,
            nonce_hash=ConsentRequest.digest(self._nonce),
        )
        request_id = await self._consent.park(request)
        self.parked = f"{self._issuer}{CONSENT_PAGE_PATH}?request={request_id}"
        return self.parked


def _answer(issued: IssuedGrant) -> OAuthToken:
    """The token response for a connection just granted or refreshed."""
    return OAuthToken(
        access_token=issued.access_secret,
        expires_in=issued.expires_in,
        refresh_token=issued.refresh_secret,
        scope=APP_SCOPE,
    )

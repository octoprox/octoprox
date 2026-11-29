# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""App sign-in's endpoints beside /mcp: the metadata documents from explicit strings, and the MCP library's OAuth
handlers under /oauth/*, each behind its per-source window, with authorize kept to the consent page, registration kept
to public clients and revocation open to them."""

from __future__ import annotations

import ipaddress
import json
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlencode, urlsplit

from mcp.server.auth.errors import stringify_pydantic_error
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.metadata import MetadataHandler, ProtectedResourceMetadataHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.revoke import (
    RevocationErrorResponse,
    RevocationHandler,
    RevocationRequest,
)
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.json_response import PydanticJSONResponse
from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from mcp.server.auth.provider import AccessToken, RefreshToken
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.server.transport_security import RequestBodyLimitMiddleware
from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata
from pydantic import ValidationError
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route, request_response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.core.client_address import client_ip, forwarded_for_of, parse_trusted
from api.core.rate_window import FixedWindow
from api.db.redis import MCP_SIGN_IN_LIMIT_KEY, MCP_SIGN_IN_LIMIT_TTL_SECONDS
from api.mcp.oauth.clients import ClientDirectory
from api.mcp.oauth.provider import OctoproxAuthorizationServer
from api.models.oauth import ClientRegistration
from api.oauth.consent import CONSENT_COOKIE, CONSENT_COOKIE_PATH, CONSENT_SECONDS
from api.oauth.documents import ClientDocuments
from api.oauth.grants import APP_SCOPE
from api.oauth.paths import (
    AUTHORIZATION_SERVER_METADATA_PATH,
    AUTHORIZE_PATH,
    CONSENT_PAGE_PATH,
    REGISTER_PATH,
    RESOURCE_METADATA_PATH,
    RESOURCE_METADATA_ROOT_PATH,
    REVOKE_PATH,
    TOKEN_PATH,
)

if TYPE_CHECKING:
    from api.core.config import Settings
    from api.db.redis import RedisClient
    from api.mcp.context import McpProcess

# Requests one source address may make to each endpoint in one window. The token endpoint gets the most room: a hosted
# app's code trades and hourly refreshes come from its few addresses.
SIGN_IN_LIMITS = {AUTHORIZE_PATH: 120, TOKEN_PATH: 600, REGISTER_PATH: 20, REVOKE_PATH: 120}
SIGN_IN_WINDOW_SECONDS = 600
# What a request to /oauth/* may send; a registration with its five redirects needs far less.
BODY_LIMIT_BYTES = 8 * 1024
# How much of an error's description the consent page's error view is handed.
ERROR_DESCRIPTION_CHARS = 200


def authorization_server_metadata(issuer: str) -> OAuthMetadata:
    """What the authorization server metadata says, from explicit strings, so the issuer is exactly the public URL and
    every endpoint is under /oauth: public clients only, PKCE with S256, client documents and the iss parameter."""
    return OAuthMetadata.model_validate(
        {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}{AUTHORIZE_PATH}",
            "token_endpoint": f"{issuer}{TOKEN_PATH}",
            "registration_endpoint": f"{issuer}{REGISTER_PATH}",
            "revocation_endpoint": f"{issuer}{REVOKE_PATH}",
            "scopes_supported": [APP_SCOPE],
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"],
            "client_id_metadata_document_supported": True,
            "authorization_response_iss_parameter_supported": True,
        }
    )


def protected_resource_metadata(issuer: str) -> ProtectedResourceMetadata:
    """What /mcp's protected resource metadata says: the resource, signed in for at this install alone."""
    return ProtectedResourceMetadata.model_validate(
        {
            "resource": f"{issuer}/mcp",
            "authorization_servers": [issuer],
            "scopes_supported": [APP_SCOPE],
        }
    )


class OAuthEndpoints:
    """App sign-in's routes, registered once with the app; :meth:`serving` binds the handlers behind them for one
    lifespan of the api, as the provider needs the runtime's services."""

    def __init__(self, settings: Settings) -> None:
        assert settings.mcp_issuer is not None  # app sign-in is on only with a public URL
        self._issuer = settings.mcp_issuer
        self._secure = self._issuer.startswith("https://")
        self._trusted = parse_trusted(settings.geo_echo_trusted_proxies)
        self._apps: dict[str, ASGIApp] = {}

    def routes(self) -> list[Route]:
        """The metadata documents, and the /oauth/* endpoints served while :meth:`serving` runs; a GET of a POST
        endpoint answers a JSON 405, never the web UI's catch-all."""
        server = MetadataHandler(authorization_server_metadata(self._issuer)).handle
        resource = ProtectedResourceMetadataHandler(
            protected_resource_metadata(self._issuer)
        ).handle
        posted = (TOKEN_PATH, REGISTER_PATH, REVOKE_PATH)
        return [
            Route(
                AUTHORIZATION_SERVER_METADATA_PATH, server, methods=["GET"], include_in_schema=False
            ),
            Route(RESOURCE_METADATA_PATH, resource, methods=["GET"], include_in_schema=False),
            Route(RESOURCE_METADATA_ROOT_PATH, resource, methods=["GET"], include_in_schema=False),
            Route(
                AUTHORIZE_PATH,
                _Bound(self._apps, AUTHORIZE_PATH),
                methods=["GET", "POST"],
                include_in_schema=False,
            ),
            *(
                Route(path, _Bound(self._apps, path), methods=["POST"], include_in_schema=False)
                for path in posted
            ),
            *(Route(path, _post_only, methods=["GET"], include_in_schema=False) for path in posted),
        ]

    @asynccontextmanager
    async def serving(self, process: McpProcess) -> AsyncIterator[None]:
        """Serve /oauth/* until the block ends, with the runtime's consent and app connections.

        The authorize and registration endpoints read client documents freely, within the install's fetch window;
        the token and revocation endpoints, which any app may call unauthenticated, read only what Redis keeps or what
        an app holding a connection already names.
        """
        runtime = process.runtime
        consent, grants = runtime.consent_service, runtime.app_grant_service
        # The runtime builds both whenever app sign-in is on.
        assert consent is not None and grants is not None
        documents = ClientDocuments(runtime.redis_client)

        def server(fetch_any: bool) -> OctoproxAuthorizationServer:
            directory = ClientDirectory(runtime.session_factory, documents, fetch_any=fetch_any)
            return OctoproxAuthorizationServer(
                directory, consent, grants, process.audit_log, issuer=self._issuer
            )

        browser, app = server(fetch_any=True), server(fetch_any=False)
        authenticator = ClientAuthenticator(app)
        authorize = ConsentOnlyAuthorize(
            browser, consent_page=f"{self._issuer}{CONSENT_PAGE_PATH}", secure=self._secure
        )
        registration = SelfRegistration(
            RegistrationHandler(
                browser, ClientRegistrationOptions(enabled=True, default_scopes=[APP_SCOPE])
            )
        )
        handlers: dict[str, Callable[[Request], Awaitable[Response]]] = {
            AUTHORIZE_PATH: authorize.handle,
            TOKEN_PATH: TokenHandler(app, authenticator).handle,
            REGISTER_PATH: registration.handle,
            REVOKE_PATH: PublicRevocation(app, authenticator).handle,
        }
        for path, handle in handlers.items():
            refusal = authorize.too_many if path == AUTHORIZE_PATH else _too_many
            self._apps[path] = _SourceWindow(
                RequestBodyLimitMiddleware(request_response(handle), BODY_LIMIT_BYTES),
                FixedWindow(
                    MCP_SIGN_IN_LIMIT_KEY,
                    limit=SIGN_IN_LIMITS[path],
                    seconds=SIGN_IN_WINDOW_SECONDS,
                    ttl_seconds=MCP_SIGN_IN_LIMIT_TTL_SECONDS,
                ),
                endpoint=path.removeprefix("/oauth/"),
                redis=runtime.redis_client,
                trusted=self._trusted,
                refusal=refusal,
            )
        try:
            yield
        finally:
            self._apps.clear()


class _Bound:
    """The ASGI app registered at one /oauth path, serving whatever handler the current lifespan bound there."""

    def __init__(self, apps: dict[str, ASGIApp], path: str) -> None:
        self._apps = apps
        self._path = path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # The lifespan serves before the app takes requests.
        await self._apps[self._path](scope, receive, send)


class _SourceWindow:
    """An endpoint behind its window of requests per source address; past it, ``refusal`` answers with the seconds left.

    The source is the peer, or behind a trusted balancer the address it saw connect (``geo.echo.trusted_proxies``).
    """

    def __init__(
        self,
        app: ASGIApp,
        window: FixedWindow,
        *,
        endpoint: str,
        redis: RedisClient,
        trusted: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
        refusal: Callable[[int], Response],
    ) -> None:
        self._app = app
        self._window = window
        self._endpoint = endpoint
        self._redis = redis
        self._trusted = trusted
        self._refusal = refusal

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = Headers(scope=scope)
        peer = scope.get("client")
        source = (
            client_ip(peer[0] if peer else None, forwarded_for_of(headers), self._trusted)
            or "unknown"
        )
        retry_after = await self._window.hit(self._redis, endpoint=self._endpoint, source=source)
        if retry_after is not None:
            await self._refusal(retry_after)(scope, receive, send)
            return
        await self._app(scope, receive, send)


class ConsentOnlyAuthorize:
    """The library's authorize, whose one redirect is to the consent page, carrying the consent cookie.

    Every other answer, an error the library would send the browser back to the app with or its JSON 400, becomes the
    consent page's error view, so the install never redirects to a URL an app names before the person answers.
    """

    def __init__(
        self, server: OctoproxAuthorizationServer, *, consent_page: str, secure: bool
    ) -> None:
        self._server = server
        self._consent_page = consent_page
        self._secure = secure

    async def handle(self, request: Request) -> Response:
        nonce = secrets.token_urlsafe(32)
        server = self._server.for_browser(nonce)
        response = await AuthorizationHandler(server).handle(request)
        if server.parked is not None and response.headers.get("location") == server.parked:
            # Lax: sent on the consent page's own calls, and on nothing a third-party page can make.
            response.set_cookie(
                CONSENT_COOKIE,
                nonce,
                max_age=CONSENT_SECONDS,
                path=CONSENT_COOKIE_PATH,
                httponly=True,
                samesite="lax",
                secure=self._secure,
            )
            return response
        error, description = _error_of(response)
        return self.error_page(error, server.refusal or description)

    def error_page(self, error: str, description: str) -> RedirectResponse:
        """The consent page's error view, with an OAuth error code and what to tell the person."""
        query = urlencode(
            {"error": error, "error_description": description[:ERROR_DESCRIPTION_CHARS]}
        )
        return RedirectResponse(
            f"{self._consent_page}?{query}", status_code=303, headers={"Cache-Control": "no-store"}
        )

    def too_many(self, retry_after: int) -> Response:
        """The error view for a source past its window: a browser lands here, so a JSON 429 would be a dead end."""
        message = f"Too many sign-ins from this address; try again in {retry_after} s"
        return self.error_page("temporarily_unavailable", message)


class SelfRegistration:
    """The library's registration for apps registering themselves (RFC 7591), within Octoprox's bounds: at most five
    redirects an app may name, bounded names, and always a public client, so no secret is ever issued."""

    def __init__(self, handler: RegistrationHandler) -> None:
        self._handler = handler

    async def handle(self, request: Request) -> Response:
        try:
            registration = ClientRegistration.model_validate_json(await request.body())
        except ValidationError as exc:
            redirects = any(error["loc"][:1] == ("redirect_uris",) for error in exc.errors())
            body = {
                "error": "invalid_redirect_uri" if redirects else "invalid_client_metadata",
                "error_description": stringify_pydantic_error(exc),
            }
            return JSONResponse(body, status_code=400)
        return await self._handler.handle(
            Request(request.scope, _replaying(registration.as_public()))
        )


# A copy of the library's RevocationRequest (mcp 2.3.0) whose client_secret may be left out, as a public client does
# (RFC 7009); the library's own requires the field.
class _PublicRevocationRequest(RevocationRequest):
    client_secret: str | None = None


@dataclass
class PublicRevocation(RevocationHandler):
    """The library's revocation, open to public clients, which the library's own refuses without a client_secret; the
    provider finds app connections only, so nothing else is revoked here.

    A fork of ``RevocationHandler.handle`` from mcp 2.3.0 changed only in its request model: compare it with the
    library's on every upgrade.
    """

    async def handle(self, request: Request) -> Response:
        try:
            client = await self.client_authenticator.authenticate_request(request)
        except AuthenticationError as e:
            return PydanticJSONResponse(
                status_code=401,
                content=RevocationErrorResponse(
                    error="unauthorized_client", error_description=e.message
                ),
            )

        try:
            form_data = await request.form()
            revocation_request = _PublicRevocationRequest.model_validate(dict(form_data))
        except ValidationError as e:
            return PydanticJSONResponse(
                status_code=400,
                content=RevocationErrorResponse(
                    error="invalid_request", error_description=stringify_pydantic_error(e)
                ),
            )

        loaders: list[Callable[[str], Awaitable[AccessToken | RefreshToken | None]]] = [
            self.provider.load_access_token,
            partial(self.provider.load_refresh_token, client),
        ]
        if revocation_request.token_type_hint == "refresh_token":
            loaders = list(reversed(loaders))

        token: None | AccessToken | RefreshToken = None
        for loader in loaders:
            token = await loader(revocation_request.token)
            if token is not None:
                break

        # if token is not found, just return HTTP 200 per the RFC
        if token and token.client_id == client.client_id:
            await self.provider.revoke_token(token)

        return Response(
            status_code=200, headers={"Cache-Control": "no-store", "Pragma": "no-cache"}
        )


def _error_of(response: Response) -> tuple[str, str]:
    """The OAuth error and description of the library's authorize answer: from the redirect it would send back to the
    app (the last of each, which the library appends), or from its JSON 400."""
    location = response.headers.get("location")
    if location:
        query = parse_qs(urlsplit(location).query)
        return query.get("error", ["invalid_request"])[-1], query.get("error_description", [""])[-1]
    try:
        body = json.loads(bytes(response.body))
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    error, description = body.get("error"), body.get("error_description")
    return (
        error if isinstance(error, str) else "invalid_request",
        description if isinstance(description, str) else "",
    )


async def _post_only(request: Request) -> Response:
    """A GET of a POST endpoint: 405 in the JSON /mcp answers it with."""
    return JSONResponse(
        {"detail": "Method Not Allowed"}, status_code=405, headers={"Allow": "POST"}
    )


def _too_many(retry_after: int) -> Response:
    """429 with Retry-After, in the OAuth error shape the app reads."""
    body = {
        "error": "temporarily_unavailable",
        "error_description": f"Too many requests; try again in {retry_after} s",
    }
    return JSONResponse(body, status_code=429, headers={"Retry-After": str(retry_after)})


def _replaying(body: bytes) -> Receive:
    """A ``receive`` that hands over ``body`` once, so the library's handler reads the registration Octoprox bounded."""
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive

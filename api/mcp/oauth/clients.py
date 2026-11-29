# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The apps app sign-in serves, as the MCP library's clients: by client document or by registration, always public."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull
from pydantic import AnyUrl

from api.db.auth_repository import ApiTokenRepository, OAuthClientRepository
from api.models.oauth import LOOPBACK_HOSTS, ClientDocument, OAuthClient
from api.oauth.grants import APP_SCOPE

if TYPE_CHECKING:
    from api.db.session import SessionFactory
    from api.oauth.documents import ClientDocuments


class AppClient(OAuthClientInformationFull):
    """An app as the library's handlers check it: a public client, its redirects matched exactly or, on the person's
    own machine, on any port (RFC 8252 7.3), and granted the one scope whatever it asks."""

    @classmethod
    def registered(cls, client: OAuthClient) -> AppClient:
        """An app that registered itself, whose name nobody vouches for."""
        return cls(
            client_id=client.id,
            client_name=client.client_name,
            redirect_uris=[AnyUrl(uri) for uri in client.redirect_uris],
            token_endpoint_auth_method="none",
            software_id=client.software_id,
            software_version=client.software_version,
        )

    @property
    def host(self) -> str | None:
        """The host that vouches for the app's name; none for an app that registered itself."""
        return None

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is None:
            return super().validate_redirect_uri(None)
        asked = urlsplit(str(redirect_uri))
        for registered in self.redirect_uris or []:
            if str(registered) == str(redirect_uri):
                return redirect_uri
            known = urlsplit(str(registered))
            loopback = asked.scheme == known.scheme == "http" and asked.hostname in LOOPBACK_HOSTS
            if loopback and (asked.hostname, asked.path, asked.query) == (
                known.hostname,
                known.path,
                known.query,
            ):
                # The port the app asked for is kept, so its code and token requests name the same redirect.
                return redirect_uri
        raise InvalidRedirectUriError(f"Redirect URI '{redirect_uri}' not registered for client")

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        return [APP_SCOPE]


class DocumentClient(AppClient):
    """An app by its client document, whose host vouches for its name; public whatever the document asks."""

    @classmethod
    def of(cls, document: ClientDocument) -> DocumentClient:
        return cls(
            client_id=document.client_id,
            client_name=document.client_name,
            redirect_uris=[AnyUrl(uri) for uri in document.redirect_uris],
            token_endpoint_auth_method="none",
        )

    @property
    def host(self) -> str | None:
        return urlsplit(self.client_id).hostname


class ClientDirectory:
    """Finds an app by client id: a client document's URL among the documents, any other id among the registrations.

    With ``fetch_any`` off, as for the token and revocation endpoints, a document is read only from Redis, or fetched
    outside the install's window for an app that holds a connection already, so those unauthenticated endpoints make
    the install fetch nothing new and a storm of sign-ins never stops a connected app's refreshes.
    """

    def __init__(
        self, session_factory: SessionFactory, documents: ClientDocuments, *, fetch_any: bool
    ) -> None:
        self._session_factory = session_factory
        self._documents = documents
        self._fetch_any = fetch_any

    async def get(self, client_id: str) -> AppClient | None:
        """The app ``client_id`` names; None when there is none. A client document that cannot be read raises
        ClientDocumentError."""
        if ClientDocument.is_document_url(client_id):
            document = await self._documents.get(client_id, fetch=self._fetch_any)
            if document is None and await self._connected(client_id):
                document = await self._documents.fetch(client_id, counted=False)
            return DocumentClient.of(document) if document is not None else None
        async with self._session_factory() as session:
            client = await OAuthClientRepository(session).get(client_id)
        return AppClient.registered(client) if client is not None else None

    async def register(self, client: OAuthClient) -> None:
        """Keep an app that registered itself."""
        async with self._session_factory() as session:
            await OAuthClientRepository(session).create(client)
            await session.commit()

    async def _connected(self, client_id: str) -> bool:
        async with self._session_factory() as session:
            return await ApiTokenRepository(session).has_grant(client_id)

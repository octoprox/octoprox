# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""App sign-in's contract: the apps, by client document or registration, a sign-in waiting for the person, what the
consent page shows and sends, and the grant an approved sign-in hands its app."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from api.core import utc_now
from api.models.auth import ApiToken
from api.models.mcp_catalogue import MCP_TOOLS
from api.models.user import User, UserRole

# What an app's name, its redirects and a client document's URL may hold, and how many redirects it may name.
CLIENT_NAME_CHARS = 100
REDIRECT_URI_CHARS = 512
MAX_REDIRECT_URIS = 5
DOCUMENT_URL_CHARS = 512
# The hosts a plain http redirect may name: an app listening on the person's own machine (RFC 8252 7.3).
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Schemes a browser acts on itself, never an app's own (RFC 8252 7.1): following one would run or show something here.
_BROWSER_SCHEMES = frozenset(
    {
        "http",
        "https",
        "javascript",
        "data",
        "file",
        "blob",
        "about",
        "vbscript",
        "filesystem",
        "view-source",
        "ws",
        "wss",
    }
)
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*")


def _redirect_kind(uri: str) -> str | None:
    """How a redirect may be followed: ``https``, ``loopback`` (http on the person's machine) or ``app`` (an app's own
    scheme); None for any other, which no app may name."""
    try:
        parts = urlsplit(uri)
    except ValueError:
        return None
    if parts.fragment:
        return None
    if parts.scheme == "https":
        return "https" if parts.hostname else None
    if parts.scheme == "http":
        return "loopback" if parts.hostname in LOOPBACK_HOSTS else None
    if _SCHEME.fullmatch(parts.scheme) and parts.scheme not in _BROWSER_SCHEMES:
        return "app"
    return None


class ClientDocument(BaseModel):
    """What an app's client document says of it (draft-ietf-oauth-client-id-metadata-document): the URL it is at is
    its client id, and its host vouches for its name. The app is a public client whatever the document asks."""

    client_id: str
    client_name: str
    redirect_uris: list[str]

    @staticmethod
    def is_document_url(client_id: str) -> bool:
        """Whether a client id is a client document's URL Octoprox reads: https on port 443, with a path and nothing
        else (no user, query, fragment or dot segments)."""
        if len(client_id) > DOCUMENT_URL_CHARS:
            return False
        try:
            parts = urlsplit(client_id)
            port = parts.port
        except ValueError:
            return False
        segments = parts.path.split("/")
        return (
            parts.scheme == "https"
            and bool(parts.hostname)
            and port in (None, 443)
            and "@" not in parts.netloc
            and parts.path not in ("", "/")
            and "." not in segments
            and ".." not in segments
            and not parts.query
            and not parts.fragment
        )

    @classmethod
    def of(cls, url: str, data: object) -> ClientDocument:
        """The document fetched from ``url``, keeping its https and loopback redirects and a name of at most 100
        characters (its host when it gives none); ValueError when it names another client id or no such redirect."""
        if not isinstance(data, dict):
            raise ValueError("it is not a JSON object")
        if data.get("client_id") != url:
            raise ValueError("its client_id is not the URL it is at")
        uris = data.get("redirect_uris")
        kept = [
            uri
            for uri in (uris if isinstance(uris, list) else [])
            if isinstance(uri, str)
            and len(uri) <= REDIRECT_URI_CHARS
            and _redirect_kind(uri) in ("https", "loopback")
        ]
        if not kept:
            raise ValueError("it names no https or loopback redirect_uris")
        name = data.get("client_name")
        named = " ".join(name.split()) if isinstance(name, str) else ""
        return cls(
            client_id=url,
            client_name=(named or urlsplit(url).hostname or url)[:CLIENT_NAME_CHARS],
            redirect_uris=kept,
        )


class ClientRegistration(BaseModel):
    """What /oauth/register takes from an app registering itself (RFC 7591) before the MCP library reads the rest:
    bounded names and at most five redirects, each https, loopback http or the app's own scheme (RFC 8252)."""

    model_config = ConfigDict(extra="allow")

    redirect_uris: list[str] = Field(min_length=1, max_length=MAX_REDIRECT_URIS)
    client_name: str | None = Field(default=None, max_length=CLIENT_NAME_CHARS)
    software_id: str | None = Field(default=None, max_length=255)
    software_version: str | None = Field(default=None, max_length=64)

    @field_validator("redirect_uris")
    @classmethod
    def _followable(cls, uris: list[str]) -> list[str]:
        for uri in uris:
            if len(uri) > REDIRECT_URI_CHARS:
                raise ValueError(f"a redirect URI may hold at most {REDIRECT_URI_CHARS} characters")
            if _redirect_kind(uri) is None:
                raise ValueError(f"{uri[:80]!r} is not an https, loopback http or app redirect URI")
        return uris

    def as_public(self) -> bytes:
        """The registration as the MCP library reads it, made a public client whatever it asked, so no secret is
        ever issued."""
        return json.dumps(
            {**self.model_dump(exclude_none=True), "token_endpoint_auth_method": "none"}
        ).encode()


class OAuthClient(BaseModel):
    """An app that registered itself at /oauth/register: always a public client, so no secret is kept."""

    id: str
    client_name: str
    redirect_uris: list[str]
    software_id: str | None = None
    software_version: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    # When it was first granted a connection; one never granted goes after a day.
    granted_at: datetime | None = None


class ConsentRequest(BaseModel):
    """A sign-in waiting for the person's answer: the app, where its answer goes, and what it asked for."""

    client_id: str
    client_name: str
    # The client document's host, which vouches for the name; None for an app that registered itself.
    client_host: str | None
    redirect_uri: str
    redirect_uri_provided_explicitly: bool
    state: str | None
    code_challenge: str
    resource: str
    # The SHA-256 of the nonce in the consent cookie of the browser that started it.
    nonce_hash: str

    @staticmethod
    def digest(nonce: str) -> str:
        return hashlib.sha256(nonce.encode("utf-8")).hexdigest()

    def started_by(self, nonce: str | None) -> bool:
        """Whether ``nonce``, from a consent cookie, is the one of the browser that started the sign-in."""
        return nonce is not None and hmac.compare_digest(self.nonce_hash, self.digest(nonce))

    def answer(self, issuer: str, **params: str) -> str:
        """The redirect back to the app carrying ``params`` with the request's state and the issuer (RFC 9207), any
        query of the app's own redirect kept."""
        parts = urlsplit(self.redirect_uri)
        query = parse_qsl(parts.query, keep_blank_values=True)
        query += [
            (key, value)
            for key, value in {**params, "state": self.state, "iss": issuer}.items()
            if value is not None
        ]
        return urlunsplit(parts._replace(query=urlencode(query)))


class ConsentTool(BaseModel):
    """A tool the app could call as the person: its name, title and whether it changes anything."""

    name: str
    title: str
    changes: bool


class ConsentView(BaseModel):
    """What the consent page shows: the app, whether a host vouches for its name, where the answer goes, and the
    tools the person's role lets it call."""

    app: str
    # The client document's host; null for an app that registered itself, whose name nobody vouches for.
    host: str | None
    # Scheme and host the browser goes back to; the scheme alone for an app's own scheme without one.
    redirect_to: str
    username: str
    role: UserRole
    tools: list[ConsentTool]
    # Days the connection lasts after its last use.
    connected_days: int

    @classmethod
    def of(cls, request: ConsentRequest, user: User, connected_days: int) -> ConsentView:
        parts = urlsplit(request.redirect_uri)
        return cls(
            app=request.client_name,
            host=request.client_host,
            redirect_to=f"{parts.scheme}://{parts.netloc}" if parts.netloc else f"{parts.scheme}:",
            username=user.username,
            role=user.role,
            tools=[
                ConsentTool(name=tool.name, title=tool.title, changes=tool.changes)
                for tool in MCP_TOOLS
                if tool.visible_to(user.role)
            ],
            connected_days=connected_days,
        )


class ConsentDecision(BaseModel):
    """The person's answer to a sign-in."""

    approve: bool


class ConsentRedirect(BaseModel):
    """Where the consent page sends the browser after an answer: back to the app, with a code or the refusal."""

    redirect_url: str


class CodeGrant(BaseModel):
    """What an approved sign-in's one-time code stands for, until the app trades it for its tokens."""

    client_id: str
    client_name: str
    redirect_uri: str
    redirect_uri_provided_explicitly: bool
    code_challenge: str
    resource: str
    user_id: str
    username: str
    # Epoch seconds, as the MCP library checks a code's expiry.
    expires_at: float
    # The code was traded before: the second try disconnects the app it created.
    replayed: bool = False

    @classmethod
    def of(cls, request: ConsentRequest, user: User, expires_at: float) -> CodeGrant:
        return cls(
            client_id=request.client_id,
            client_name=request.client_name,
            redirect_uri=request.redirect_uri,
            redirect_uri_provided_explicitly=request.redirect_uri_provided_explicitly,
            code_challenge=request.code_challenge,
            resource=request.resource,
            user_id=user.id,
            username=user.username,
            expires_at=expires_at,
        )


@dataclass(frozen=True)
class IssuedGrant:
    """An app connection just granted or refreshed, with its secrets: the only time they exist outside the app."""

    token: ApiToken
    access_secret: str
    refresh_secret: str

    @property
    def expires_in(self) -> int:
        """Whole seconds the access token has left, at least one."""
        assert self.token.expires_at is not None  # an app connection's access token always expires
        return max(1, int((self.token.expires_at - utc_now()).total_seconds()))

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""App sign-in: Octoprox as its own OAuth server for AI apps, from the metadata through the consent API to /mcp.

The install's public URL is ``http://localhost``, where OAuth allows plain http. Apps identify with a client document
the api fetches through its egress guard (answered here by :class:`~tests.oauth.conftest.Documents`) or register
themselves; each approved sign-in becomes one MCP-only token row of the person who approved it.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from http.cookies import Morsel, SimpleCookie
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx2
import pytest
from fastapi import FastAPI
from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)
from pydantic import AnyUrl
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.testclient import TestClient

import api.core.rate_window
import api.mcp.oauth.routes
import api.oauth.grants
from api.core import utc_now
from api.core.api_tokens import generate_token
from api.core.auth import APP_SIGN_IN_OFF
from api.core.roles import Role
from api.core.session_tokens import create_jwt
from api.db.auth_repository import ApiTokenRepository
from api.db.models import ApiTokenModel, OAuthClientModel
from api.db.redis import MCP_CLIENT_DOC_KEY
from api.models.auth import ApiToken
from api.models.mcp_catalogue import MCP_TOOLS
from api.models.proxy import ProxyStatus
from api.models.user import UserRole
from api.oauth.consent import CONSENT_COOKIE
from api.oauth.documents import FETCHES_PER_WINDOW
from api.oauth.paths import AUTHORIZE_PATH
from tests.conftest import Clock, api_runtime, on_app_loop
from tests.mcp.conftest import LEGACY, MODERN, McpClient, issue_token
from tests.mcp.test_read_tools import _project
from tests.models.test_oauth import CHATGPT_DOCUMENT, CLAUDE_CODE_DOCUMENT
from tests.oauth.conftest import Documents, serve_documents
from tests.routes.test_attention import _check, _connector, _proxies
from tests.routes.test_auth import HookRecorder

ISSUER = "http://localhost"
RESOURCE = f"{ISSUER}/mcp"
CONSENT = f"{ISSUER}/oauth/consent"
RESOURCE_METADATA = f"{ISSUER}/.well-known/oauth-protected-resource/mcp"
APP_ID = "https://app.example.com/oauth/client.json"
REDIRECT = "https://app.example.com/callback"
APP = {"client_id": APP_ID, "client_name": "Tool", "redirect_uris": [REDIRECT]}
PASSWORD = "right-pass-1"
# Epoch seconds at the start of a ten-minute window, so a test's requests share one.
WINDOW_START = 1_800_000_000.0


@pytest.fixture
def test_settings(test_settings: Any) -> Any:
    """The MCP test settings with a loopback public URL, where apps may sign in over plain http."""
    test_settings.public_url = ISSUER
    return test_settings


@pytest.fixture(autouse=True)
def _empty_tables(db_session: AsyncSession) -> None:
    """Every test starts on empty tables, before its app does."""


@pytest.fixture
def documents(monkeypatch: pytest.MonkeyPatch) -> Documents:
    return serve_documents(monkeypatch)


@pytest.fixture
def hooks(app_with_lifespan: FastAPI, monkeypatch: pytest.MonkeyPatch) -> HookRecorder:
    return HookRecorder.install(app_with_lifespan, monkeypatch)


@pytest.fixture
def client(
    app_with_lifespan: FastAPI, hooks: HookRecorder, documents: Documents
) -> Iterator[TestClient]:
    """The api with app sign-in on, its token hooks recorded and the test app's client document served."""
    documents.serve(APP)
    with TestClient(app_with_lifespan) as client:
        yield client


@dataclass(frozen=True)
class Person:
    """A person's account and a session of theirs."""

    id: str
    username: str
    headers: dict[str, str]


def person(client: TestClient, admin: dict[str, str], role: str = "editor") -> Person:
    username = f"person-{role}-{uuid4().hex[:8]}"
    created = client.post(
        "/api/v1/users",
        json={"username": username, "password": PASSWORD, "role": role},
        headers=admin,
    )
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]
    token = create_jwt(
        {"sub": username, "user_id": user_id, "role": role}, "test-jwt-secret-key", 1
    )
    return Person(user_id, username, {"Authorization": f"Bearer {token}"})


def pkce() -> tuple[str, str]:
    """A PKCE verifier and its S256 challenge."""
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).decode().rstrip("=")


def authorize(
    client: TestClient,
    client_id: str = APP_ID,
    *,
    redirect_uri: str = REDIRECT,
    challenge: str | None = "c" * 43,
    **params: str | None,
) -> Any:
    """The browser's GET of /oauth/authorize; a param of None is left out."""
    query: dict[str, str | None] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "s1",
        "scope": "mcp",
        "resource": RESOURCE,
        **params,
    }
    return client.get(
        AUTHORIZE_PATH,
        params={k: v for k, v in query.items() if v is not None},
        follow_redirects=False,
    )


@dataclass(frozen=True)
class Started:
    """A sign-in parked for the person: its request id and the consent cookie the browser got."""

    request_id: str
    cookie: Morsel[str]

    @property
    def headers(self) -> dict[str, str]:
        return {"Cookie": f"{CONSENT_COOKIE}={self.cookie.value}"}


def started(client: TestClient, response: Any) -> Started:
    """The sign-in an authorize answer parked, its cookie taken out of the client's jar to be sent by hand."""
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert location.startswith(f"{CONSENT}?request="), location
    cookie = SimpleCookie(response.headers["set-cookie"])[CONSENT_COOKIE]
    client.cookies.clear()
    return Started(parse_qs(urlsplit(location).query)["request"][0], cookie)


def decide(client: TestClient, someone: Person, sign_in: Started, *, approve: bool = True) -> Any:
    return client.post(
        f"/api/v1/oauth/requests/{sign_in.request_id}/decision",
        json={"approve": approve},
        headers={**someone.headers, **sign_in.headers},
    )


def answered(response: Any) -> dict[str, str]:
    """The query of the redirect back to the app."""
    assert response.status_code == 200, response.text
    return {
        key: values[-1]
        for key, values in parse_qs(urlsplit(response.json()["redirect_url"]).query).items()
    }


def code_for(
    client: TestClient,
    someone: Person,
    challenge: str,
    client_id: str = APP_ID,
    redirect_uri: str = REDIRECT,
) -> str:
    """A one-time code ``someone`` approved for the app."""
    sign_in = started(
        client, authorize(client, client_id, redirect_uri=redirect_uri, challenge=challenge)
    )
    return answered(decide(client, someone, sign_in))["code"]


def trade(
    client: TestClient,
    code: str,
    verifier: str,
    client_id: str = APP_ID,
    redirect_uri: str = REDIRECT,
) -> Any:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": verifier,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "resource": RESOURCE,
    }
    return client.post("/oauth/token", data=data)


def refresh(client: TestClient, refresh_token: str, client_id: str = APP_ID) -> Any:
    return client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )


def connect(
    client: TestClient, someone: Person, client_id: str = APP_ID, redirect_uri: str = REDIRECT
) -> dict[str, Any]:
    """The tokens of a connection ``someone`` approved for the app."""
    verifier, challenge = pkce()
    response = trade(
        client,
        code_for(client, someone, challenge, client_id, redirect_uri),
        verifier,
        client_id,
        redirect_uri,
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


def connections(client: TestClient, admin: dict[str, str], someone: Person) -> list[dict[str, Any]]:
    """The person's app connections as their token list shows them."""
    tokens = client.get(f"/api/v1/users/{someone.id}/tokens", headers=admin).json()["tokens"]
    return [token for token in tokens if token["connected_app"] is not None]


def mcp_status(client: TestClient, access_token: str) -> int:
    return McpClient(client, access_token).post("tools/list").status_code


def _error(response: Any) -> tuple[int, str, str]:
    body = response.json()
    return response.status_code, body["error"], body.get("error_description", "")


def _error_page(response: Any) -> dict[str, str]:
    """The consent page's error view an authorize answer sends the browser to, never the app."""
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    assert location.startswith(f"{CONSENT}?error="), location
    assert "set-cookie" not in response.headers
    return {key: values[-1] for key, values in parse_qs(urlsplit(location).query).items()}


def _revoked_by_app_sign_in(hooks: HookRecorder) -> list[str]:
    return [
        call["token"]
        for name, call in hooks.told("token_revoked")
        if call["by"] == "app sign-in" and call["stored"] is False
    ]


class TestMetadata:
    def test_the_authorization_server_metadata_names_the_issuer_exactly(
        self, client: TestClient
    ) -> None:
        response = client.get("/.well-known/oauth-authorization-server")

        assert response.status_code == 200
        assert response.json() == {
            "issuer": ISSUER,
            "authorization_endpoint": f"{ISSUER}/oauth/authorize",
            "token_endpoint": f"{ISSUER}/oauth/token",
            "registration_endpoint": f"{ISSUER}/oauth/register",
            "scopes_supported": ["mcp"],
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint": f"{ISSUER}/oauth/revoke",
            "revocation_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"],
            "client_id_metadata_document_supported": True,
            "authorization_response_iss_parameter_supported": True,
        }

    @pytest.mark.parametrize(
        "path",
        ["/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"],
    )
    def test_mcp_s_resource_metadata_names_this_install(
        self, client: TestClient, path: str
    ) -> None:
        assert client.get(path).json() == {
            "resource": RESOURCE,
            "authorization_servers": [ISSUER],
            "scopes_supported": ["mcp"],
            "bearer_methods_supported": ["header"],
        }

    def test_any_other_well_known_path_is_a_json_404(self, client: TestClient) -> None:
        response = client.get("/.well-known/openid-configuration")

        assert (response.status_code, response.json()) == (404, {"detail": "Not Found"})

    def test_mcp_s_401_names_where_apps_learn_to_sign_in(self, client: TestClient) -> None:
        unauthenticated = McpClient(client, None).post("tools/list")
        refused = McpClient(client, "octo_unknown").post("tools/list")

        description = refused.json()["error_description"]
        assert (unauthenticated.status_code, refused.status_code) == (401, 401)
        assert (
            unauthenticated.headers["www-authenticate"]
            == f'Bearer resource_metadata="{RESOURCE_METADATA}"'
        )
        assert refused.headers["www-authenticate"] == (
            f'Bearer error="invalid_token", error_description="{description}", resource_metadata="{RESOURCE_METADATA}"'
        )


class TestAuthorize:
    def test_the_sign_in_waits_on_the_consent_page_with_a_cookie_for_the_consent_api(
        self, client: TestClient
    ) -> None:
        sign_in = started(client, authorize(client))

        cookie = sign_in.cookie
        assert len(cookie.value) >= 43
        assert (
            cookie["path"],
            cookie["max-age"],
            cookie["samesite"].lower(),
            cookie["httponly"],
        ) == ("/api/v1/oauth", "600", "lax", True)
        # Plain http on loopback: a Secure cookie would never come back.
        assert not cookie["secure"]

    def test_on_https_the_cookie_is_secure(
        self, build_app: Callable[..., FastAPI], documents: Documents
    ) -> None:
        documents.serve(APP)
        with TestClient(build_app(Role.API, public_url="https://proxy.example.com")) as client:
            response = authorize(client, resource="https://proxy.example.com/mcp")

        assert response.headers["location"].startswith(
            "https://proxy.example.com/oauth/consent?request="
        )
        assert SimpleCookie(response.headers["set-cookie"])[CONSENT_COOKIE]["secure"]

    def test_a_loopback_redirect_on_any_port_is_claude_code_s(
        self, client: TestClient, documents: Documents
    ) -> None:
        documents.serve(CLAUDE_CODE_DOCUMENT)

        response = authorize(
            client,
            CLAUDE_CODE_DOCUMENT["client_id"],
            redirect_uri="http://localhost:54321/callback",
        )

        started(client, response)

    @pytest.mark.parametrize(
        ("params", "error", "says"),
        [
            ({"client_id": "3f1c9a2e-0000-4000-8000-000000000000"}, "invalid_request", "not found"),
            (
                {"client_id": "https://gone.example.com/client"},
                "invalid_request",
                "could not be read: it answered HTTP 404",
            ),
            (
                {"redirect_uri": "https://evil.example/callback"},
                "invalid_request",
                "not registered",
            ),
            # Each of these the library would send back to the app's redirect: anyone can host a client document.
            (
                {"resource": "https://evil.example/mcp"},
                "invalid_target",
                "signs apps in for http://localhost/mcp only",
            ),
            ({"challenge": None}, "invalid_request", "code_challenge"),
            ({"response_type": "token"}, "unsupported_response_type", ""),
        ],
    )
    def test_an_error_before_consent_lands_on_the_consent_page_never_the_app(
        self, client: TestClient, params: dict[str, Any], error: str, says: str
    ) -> None:
        query = _error_page(authorize(client, **params))

        assert query["error"] == error
        assert says in query["error_description"]

    def test_a_source_past_its_window_lands_on_the_consent_page(
        self,
        build_app: Callable[..., FastAPI],
        documents: Documents,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(api.core.rate_window, "time", Clock(WINDOW_START))
        monkeypatch.setitem(api.mcp.oauth.routes.SIGN_IN_LIMITS, AUTHORIZE_PATH, 2)
        documents.serve(APP)
        with TestClient(build_app(Role.API)) as client:
            for _ in range(2):
                started(client, authorize(client))
            query = _error_page(authorize(client))

        assert query["error"] == "temporarily_unavailable"
        assert query["error_description"].startswith(
            "Too many sign-ins from this address; try again in "
        )


class TestConsentApi:
    def test_the_page_shows_the_app_and_what_the_person_s_role_lets_it_call(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        viewer = person(client, auth_headers, "viewer")
        sign_in = started(client, authorize(client))

        response = client.get(
            f"/api/v1/oauth/requests/{sign_in.request_id}",
            headers={**viewer.headers, **sign_in.headers},
        )

        assert response.status_code == 200, response.text
        assert response.json() == {
            "app": "Tool",
            "host": "app.example.com",
            "redirect_to": "https://app.example.com",
            "username": viewer.username,
            "role": "viewer",
            "tools": [
                {"name": tool.name, "title": tool.title, "changes": tool.changes}
                for tool in MCP_TOOLS
                if tool.visible_to(UserRole.VIEWER)
            ],
            "connected_days": 30,
        }

    def test_an_app_that_registered_itself_has_no_host_to_vouch_for_it(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        editor = person(client, auth_headers)
        registered = client.post(
            "/oauth/register",
            json={"client_name": "ChatGPT", "redirect_uris": ["cursor://tool/cb"]},
        ).json()
        sign_in = started(
            client, authorize(client, registered["client_id"], redirect_uri="cursor://tool/cb")
        )

        view = client.get(
            f"/api/v1/oauth/requests/{sign_in.request_id}",
            headers={**editor.headers, **sign_in.headers},
        ).json()

        assert (view["app"], view["host"], view["redirect_to"]) == (
            "ChatGPT",
            None,
            "cursor://tool",
        )

    def test_only_a_session_may_answer(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        editor = person(client, auth_headers)
        full = client.post(
            "/api/v1/users/me/tokens", json={"name": "ci"}, headers=editor.headers
        ).json()["token"]
        assistant = client.post(
            "/api/v1/users/me/tokens", json={"name": "a", "mcp_only": True}, headers=editor.headers
        ).json()
        sign_in = started(client, authorize(client))

        answers = [
            client.get(
                f"/api/v1/oauth/requests/{sign_in.request_id}",
                headers={"Authorization": f"Bearer {token}", **sign_in.headers},
            )
            for token in (full, assistant["token"])
        ]

        assert [(a.status_code, a.json()["detail"]) for a in answers] == [
            (403, "Sign in to the UI or with a password to connect an app"),
            (403, "This token is for AI assistants and works only at /mcp"),
        ]

    def test_only_the_browser_that_started_it_may_answer(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        editor = person(client, auth_headers)
        sign_in = started(client, authorize(client))
        other = started(client, authorize(client))
        path = f"/api/v1/oauth/requests/{sign_in.request_id}"

        for cookies in ({}, other.headers):
            response = client.get(path, headers={**editor.headers, **cookies})
            assert (response.status_code, response.json()["detail"]) == (
                403,
                "This sign-in started in another browser; start it again from the app in this one",
            )
        # A forwarded link answered from the wrong browser leaves the sign-in waiting for its own.
        assert decide(client, editor, Started(sign_in.request_id, other.cookie)).status_code == 403
        assert decide(client, editor, sign_in).status_code == 200

    def test_a_sign_in_is_answered_once(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        editor = person(client, auth_headers)
        sign_in = started(client, authorize(client))

        first, again = decide(client, editor, sign_in), decide(client, editor, sign_in)
        unknown = client.get(
            "/api/v1/oauth/requests/unknown", headers={**editor.headers, **sign_in.headers}
        )

        assert "code" in answered(first)
        expired = "This sign-in has expired or was answered already; start it again from the app"
        assert [(r.status_code, r.json()["detail"]) for r in (again, unknown)] == [
            (404, expired),
            (404, expired),
        ]
        # The answer takes the cookie back.
        assert (
            f'{CONSENT_COOKIE}=""' in first.headers["set-cookie"]
            and "Max-Age=0" in first.headers["set-cookie"]
        )

    def test_a_disabled_person_connects_nothing(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        editor = person(client, auth_headers)
        assert (
            client.patch(
                f"/api/v1/users/{editor.id}", json={"is_active": False}, headers=auth_headers
            ).status_code
            == 200
        )
        sign_in = started(client, authorize(client))

        response = decide(client, editor, sign_in)

        assert (response.status_code, response.json()["detail"]) == (
            403,
            "Only an active person's account can connect an app",
        )

    def test_a_refusal_goes_back_to_the_app_as_access_denied(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        editor = person(client, auth_headers)

        query = answered(decide(client, editor, started(client, authorize(client)), approve=False))

        assert query == {"error": "access_denied", "state": "s1", "iss": ISSUER}


class TestConnections:
    def test_a_traded_code_is_an_mcp_only_connection_in_the_person_s_token_list(
        self, client: TestClient, auth_headers: dict[str, str], hooks: HookRecorder
    ) -> None:
        editor = person(client, auth_headers)
        verifier, challenge = pkce()
        query = answered(
            decide(client, editor, started(client, authorize(client, challenge=challenge)))
        )

        response = trade(client, query["code"], verifier)

        assert (query["state"], query["iss"]) == ("s1", ISSUER)
        assert response.status_code == 200, response.text
        tokens = response.json()
        assert tokens["access_token"].startswith("octo_") and tokens["refresh_token"].startswith(
            "octr_"
        )
        assert (tokens["token_type"], tokens["scope"]) == ("Bearer", "mcp")
        assert 3590 <= tokens["expires_in"] <= 3600
        # It is the person's, with their role's tools, and nothing else takes it.
        names = [tool["name"] for tool in McpClient(client, tokens["access_token"]).tools()]
        assert names == [tool.name for tool in MCP_TOOLS if tool.visible_to(UserRole.EDITOR)]
        projects = client.get(
            "/api/v1/projects", headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )
        assert (projects.status_code, projects.json()["detail"]) == (
            403,
            "This token is for AI assistants and works only at /mcp",
        )
        [listed] = connections(client, auth_headers, editor)
        assert (listed["name"], listed["connected_app"], listed["mcp_only"], listed["expired"]) == (
            "Tool",
            {"name": "Tool", "host": "app.example.com"},
            True,
            False,
        )
        assert listed["expires_at"] > (utc_now() + timedelta(days=29)).isoformat()
        assert hooks.told("token_issued") == [
            ("token_issued", {"by": editor.username, "token": "Tool", "stored": True})
        ]

    def test_a_code_traded_with_the_wrong_verifier_is_spent(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        editor = person(client, auth_headers)
        verifier, challenge = pkce()
        code = code_for(client, editor, challenge)

        assert _error(trade(client, code, "wrong" * 10)) == (
            400,
            "invalid_grant",
            "incorrect code_verifier",
        )
        assert _error(trade(client, code, verifier)) == (
            400,
            "invalid_grant",
            "authorization code does not exist",
        )
        assert connections(client, auth_headers, editor) == []

    def test_a_code_traded_twice_disconnects_the_app_it_connected(
        self, client: TestClient, auth_headers: dict[str, str], hooks: HookRecorder
    ) -> None:
        editor = person(client, auth_headers)
        verifier, challenge = pkce()
        code = code_for(client, editor, challenge)
        first = trade(client, code, verifier).json()

        replayed = trade(client, code, verifier)

        assert _error(replayed) == (400, "invalid_grant", "authorization code does not exist")
        assert mcp_status(client, first["access_token"]) == 401
        assert connections(client, auth_headers, editor) == []
        assert _revoked_by_app_sign_in(hooks) == ["Tool"]

    def test_a_refresh_rotates_both_tokens_and_a_retry_within_the_grace_window_gets_the_same_pair(
        self, client: TestClient, auth_headers: dict[str, str], hooks: HookRecorder
    ) -> None:
        editor = person(client, auth_headers)
        first = connect(client, editor)

        rotated = refresh(client, first["refresh_token"])
        retried = refresh(client, first["refresh_token"])

        assert rotated.status_code == 200, rotated.text
        pair = (rotated.json()["access_token"], rotated.json()["refresh_token"])
        assert pair != (first["access_token"], first["refresh_token"])
        assert (retried.json()["access_token"], retried.json()["refresh_token"]) == pair
        assert (mcp_status(client, first["access_token"]), mcp_status(client, pair[0])) == (
            401,
            200,
        )
        # The same row: no new list entry, no new token issued.
        assert len(connections(client, auth_headers, editor)) == 1
        assert len(hooks.told("token_issued")) == 1

    def test_concurrent_refreshes_get_the_same_pair(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        editor = person(client, auth_headers)
        first = connect(client, editor)

        async def both() -> list[httpx2.Response]:
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=client.app), base_url=ISSUER
            ) as http:
                data = {
                    "grant_type": "refresh_token",
                    "refresh_token": first["refresh_token"],
                    "client_id": APP_ID,
                }
                return list(
                    await asyncio.gather(*(http.post("/oauth/token", data=data) for _ in range(2)))
                )

        answers = on_app_loop(client, both)

        assert [answer.status_code for answer in answers] == [200, 200]
        assert answers[0].json()["refresh_token"] == answers[1].json()["refresh_token"]
        assert answers[0].json()["access_token"] == answers[1].json()["access_token"]

    def test_a_replaced_refresh_token_used_after_the_grace_window_disconnects_the_app(
        self,
        client: TestClient,
        auth_headers: dict[str, str],
        hooks: HookRecorder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        editor = person(client, auth_headers)
        first = connect(client, editor)
        second = refresh(client, first["refresh_token"]).json()
        later = utc_now() + timedelta(seconds=61)
        monkeypatch.setattr(api.oauth.grants, "utc_now", lambda: later)

        reused = refresh(client, first["refresh_token"])

        assert _error(reused) == (
            400,
            "invalid_grant",
            "This refresh token was used before, so the app was disconnected; connect it again",
        )
        assert _error(refresh(client, second["refresh_token"]))[:2] == (400, "invalid_grant")
        assert mcp_status(client, second["access_token"]) == 401
        assert _revoked_by_app_sign_in(hooks) == ["Tool"]

    def test_a_new_connection_of_the_same_app_replaces_the_older_one(
        self, client: TestClient, auth_headers: dict[str, str], hooks: HookRecorder
    ) -> None:
        editor = person(client, auth_headers)
        older = connect(client, editor)

        newer = connect(client, editor)

        assert (
            mcp_status(client, older["access_token"]),
            mcp_status(client, newer["access_token"]),
        ) == (401, 200)
        assert len(connections(client, auth_headers, editor)) == 1
        assert _revoked_by_app_sign_in(hooks) == ["Tool"]
        assert [call["by"] for _, call in hooks.told("token_issued")] == [
            editor.username,
            editor.username,
        ]

    def test_a_disabled_person_s_connection_ends_at_its_refresh(
        self, client: TestClient, auth_headers: dict[str, str], hooks: HookRecorder
    ) -> None:
        editor = person(client, auth_headers)
        tokens = connect(client, editor)
        client.patch(f"/api/v1/users/{editor.id}", json={"is_active": False}, headers=auth_headers)

        assert (
            McpClient(client, tokens["access_token"]).post("tools/list").json()["error_description"]
            == "Account is disabled"
        )
        assert _error(refresh(client, tokens["refresh_token"])) == (
            400,
            "invalid_grant",
            "The account this app signed in as is disabled",
        )
        assert connections(client, auth_headers, editor) == []
        assert _revoked_by_app_sign_in(hooks) == ["Tool"]

    def test_a_connection_granted_for_another_public_url_does_not_refresh(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        editor = person(client, auth_headers)
        tokens = connect(client, editor)

        async def moved() -> None:
            async with api_runtime(client).session_factory() as session:
                await session.execute(
                    update(ApiTokenModel).values(resource="https://old.example.com/mcp")
                )
                await session.commit()

        on_app_loop(client, moved)

        assert _error(refresh(client, tokens["refresh_token"])) == (
            400,
            "invalid_grant",
            "Octoprox's public URL changed since this app signed in; connect it again",
        )

    @pytest.mark.parametrize("which", ["access_token", "refresh_token"])
    def test_the_app_revokes_its_connection_without_a_client_secret(
        self, client: TestClient, auth_headers: dict[str, str], hooks: HookRecorder, which: str
    ) -> None:
        editor = person(client, auth_headers)
        tokens = connect(client, editor)

        revoked = client.post("/oauth/revoke", data={"token": tokens[which], "client_id": APP_ID})

        assert revoked.status_code == 200, revoked.text
        assert mcp_status(client, tokens["access_token"]) == 401
        assert _error(refresh(client, tokens["refresh_token"]))[:2] == (400, "invalid_grant")
        assert _revoked_by_app_sign_in(hooks) == ["Tool"]

    def test_revocation_ends_app_connections_only(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        connect(client, person(client, auth_headers))
        pasted = issue_token(client, auth_headers, "viewer")

        revoked = client.post("/oauth/revoke", data={"token": pasted, "client_id": APP_ID})

        assert revoked.status_code == 200
        assert mcp_status(client, pasted) == 200

    def test_the_token_endpoint_fetches_no_document_it_has_not_seen(
        self, client: TestClient, documents: Documents
    ) -> None:
        unseen = documents.serve({**APP, "client_id": "https://unseen.example.com/client"})

        response = trade(client, "code", "verifier", client_id=unseen)

        assert (response.status_code, response.json()["error"]) == (401, "invalid_client")
        assert unseen not in documents.fetched

    def test_the_token_endpoint_fetches_the_document_of_a_connected_app_again(
        self, client: TestClient, auth_headers: dict[str, str], documents: Documents
    ) -> None:
        tokens = connect(client, person(client, auth_headers))
        key = MCP_CLIENT_DOC_KEY.format(digest=hashlib.sha256(APP_ID.encode()).hexdigest())
        on_app_loop(client, api_runtime(client).redis_client.client.delete, key)

        assert refresh(client, tokens["refresh_token"]).status_code == 200
        assert documents.fetched == [APP_ID, APP_ID]

    def test_a_storm_of_sign_ins_stops_new_apps_while_a_connected_app_still_refreshes(
        self,
        client: TestClient,
        auth_headers: dict[str, str],
        documents: Documents,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One address fills the install's document window with apps that have no connection; a connected app whose
        Redis copy expired is fetched outside it."""
        monkeypatch.setattr(api.core.rate_window, "time", Clock(WINDOW_START))
        tokens = connect(client, person(client, auth_headers))
        for n in range(FETCHES_PER_WINDOW):
            _error_page(authorize(client, f"https://junk{n}.example.com/client"))
        newcomer = documents.serve({**APP, "client_id": "https://new.example.com/client"})
        refused = _error_page(authorize(client, newcomer))
        key = MCP_CLIENT_DOC_KEY.format(digest=hashlib.sha256(APP_ID.encode()).hexdigest())
        on_app_loop(client, api_runtime(client).redis_client.client.delete, key)

        refreshed = refresh(client, tokens["refresh_token"])

        assert (
            refused["error_description"]
            == "Too many apps are signing in just now; try again in a few minutes"
        )
        assert newcomer not in documents.fetched
        assert refreshed.status_code == 200, refreshed.text
        assert documents.fetched.count(APP_ID) == 2

    def test_chatgpt_s_document_asking_for_private_key_jwt_signs_in_as_a_public_client(
        self, client: TestClient, auth_headers: dict[str, str], documents: Documents
    ) -> None:
        documents.serve(CHATGPT_DOCUMENT)

        tokens = connect(
            client,
            person(client, auth_headers),
            CHATGPT_DOCUMENT["client_id"],
            CHATGPT_DOCUMENT["redirect_uris"][0],
        )

        assert (
            refresh(client, tokens["refresh_token"], CHATGPT_DOCUMENT["client_id"]).status_code
            == 200
        )

    def test_a_loopback_redirect_keeps_its_port_from_code_to_token(
        self, client: TestClient, auth_headers: dict[str, str], documents: Documents
    ) -> None:
        documents.serve(CLAUDE_CODE_DOCUMENT)
        redirect = "http://127.0.0.1:54321/callback"
        verifier, challenge = pkce()
        code = code_for(
            client,
            person(client, auth_headers),
            challenge,
            CLAUDE_CODE_DOCUMENT["client_id"],
            redirect,
        )

        assert (
            trade(client, code, verifier, CLAUDE_CODE_DOCUMENT["client_id"], redirect).status_code
            == 200
        )

    def test_the_token_list_shows_a_connection_until_its_refresh_token_lapses(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        editor = person(client, auth_headers)
        _stored_connection(
            client, editor, access_for=-timedelta(minutes=5), refresh_for=timedelta(days=3)
        )
        _stored_connection(
            client, editor, access_for=-timedelta(days=31), refresh_for=-timedelta(days=1)
        )

        listed = sorted(
            connections(client, auth_headers, editor), key=lambda token: token["expires_at"]
        )

        # Between its hourly access tokens it is connected; its expiry is its refresh token's.
        assert [token["expired"] for token in listed] == [True, False]
        assert listed[1]["expires_at"] > (utc_now() + timedelta(days=2)).isoformat()

    def test_disconnecting_in_the_token_list_ends_the_connection(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        editor = person(client, auth_headers)
        tokens = connect(client, editor)
        [listed] = connections(client, auth_headers, editor)

        assert (
            client.delete(
                f"/api/v1/users/me/tokens/{listed['id']}", headers=editor.headers
            ).status_code
            == 204
        )
        assert mcp_status(client, tokens["access_token"]) == 401
        assert _error(refresh(client, tokens["refresh_token"])) == (
            400,
            "invalid_grant",
            "refresh token does not exist",
        )


class TestRegistration:
    def test_an_app_registers_as_a_public_client_whatever_it_asks(self, client: TestClient) -> None:
        response = client.post(
            "/oauth/register",
            json={
                "client_name": "Cursor",
                "redirect_uris": [
                    "cursor://anysphere.cursor-retrieval/oauth/callback",
                    "http://127.0.0.1/callback",
                ],
                "token_endpoint_auth_method": "client_secret_post",
                "software_id": "cursor",
                "software_version": "1.0",
            },
        )

        assert response.status_code == 201, response.text
        body = response.json()
        assert (body["token_endpoint_auth_method"], body.get("client_secret")) == ("none", None)

        async def stored() -> OAuthClientModel | None:
            async with api_runtime(client).session_factory() as session:
                return await session.get(OAuthClientModel, body["client_id"])

        row = on_app_loop(client, stored)
        assert row is not None
        assert (row.client_name, row.redirect_uris, row.software_id, row.granted_at) == (
            "Cursor",
            ["cursor://anysphere.cursor-retrieval/oauth/callback", "http://127.0.0.1/callback"],
            "cursor",
            None,
        )

    def test_a_registered_app_connects_and_is_marked_granted(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        registered = client.post(
            "/oauth/register",
            json={"client_name": "Tool", "redirect_uris": ["http://127.0.0.1/cb"]},
        ).json()

        tokens = connect(
            client,
            person(client, auth_headers),
            registered["client_id"],
            "http://127.0.0.1:8123/cb",
        )

        assert refresh(client, tokens["refresh_token"], registered["client_id"]).status_code == 200

        async def granted() -> object:
            async with api_runtime(client).session_factory() as session:
                row = await session.get(OAuthClientModel, registered["client_id"])
                return row.granted_at if row else None

        assert on_app_loop(client, granted) is not None

    @pytest.mark.parametrize(
        ("body", "error"),
        [
            ({"redirect_uris": ["javascript:alert(1)"]}, "invalid_redirect_uri"),
            ({"redirect_uris": ["http://evil.example/cb"]}, "invalid_redirect_uri"),
            (
                {"redirect_uris": [f"https://app.example.com/{n}" for n in range(6)]},
                "invalid_redirect_uri",
            ),
            (
                {"redirect_uris": ["https://app.example.com/cb"], "client_name": "x" * 101},
                "invalid_client_metadata",
            ),
            (
                {"redirect_uris": ["https://app.example.com/cb"], "software_version": "x" * 65},
                "invalid_client_metadata",
            ),
        ],
    )
    def test_what_octoprox_bounds_is_refused_before_the_library_reads_it(
        self, client: TestClient, body: dict[str, Any], error: str
    ) -> None:
        response = client.post("/oauth/register", json=body)

        assert (response.status_code, response.json()["error"]) == (400, error)

    def test_a_body_past_its_limit_is_refused(self, client: TestClient) -> None:
        response = client.post(
            "/oauth/register",
            content=b"{" + b" " * 9000 + b"}",
            headers={"Content-Type": "application/json"},
        )

        assert response.status_code == 413

    def test_a_source_past_twenty_registrations_in_ten_minutes_waits(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(api.core.rate_window, "time", Clock(WINDOW_START + 30))
        body = {"client_name": "Tool", "redirect_uris": ["http://127.0.0.1/cb"]}

        answers = [client.post("/oauth/register", json=body) for _ in range(21)]

        assert {answer.status_code for answer in answers[:20]} == {201}
        assert (
            answers[20].status_code,
            answers[20].headers["retry-after"],
            answers[20].json()["error"],
        ) == (429, "570", "temporarily_unavailable")


class _Stored:
    """The SDK client's token storage, in memory."""

    def __init__(self) -> None:
        self.tokens: OAuthToken | None = None
        self.client: OAuthClientInformationFull | None = None

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.client

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.client = client_info


def _sdk_sign_in(
    client: TestClient, someone: Person, mode: str, *, client_metadata_url: str | None
) -> tuple[list[str], str]:
    """The SDK's own OAuth client, signing in through the consent API as ``someone`` and listing the tools; the names
    and the access token it got."""

    async def run() -> tuple[list[str], str]:
        transport = httpx2.ASGITransport(app=client.app)
        browser = httpx2.AsyncClient(transport=transport, base_url=ISSUER)
        landed: dict[str, str] = {}

        async def redirect_handler(url: str) -> None:
            # The person's browser: the authorize redirect sets the cookie the consent page's calls carry.
            response = await browser.get(url, follow_redirects=False)
            location = response.headers["location"]
            cookie = SimpleCookie(response.headers["set-cookie"])[CONSENT_COOKIE].value
            request_id = parse_qs(urlsplit(location).query)["request"][0]
            decided = await browser.post(
                f"/api/v1/oauth/requests/{request_id}/decision",
                json={"approve": True},
                headers={**someone.headers, "Cookie": f"{CONSENT_COOKIE}={cookie}"},
            )
            landed.update(
                {
                    k: v[-1]
                    for k, v in parse_qs(urlsplit(decided.json()["redirect_url"]).query).items()
                }
            )

        async def callback_handler() -> AuthorizationCodeResult:
            return AuthorizationCodeResult(
                code=landed["code"], state=landed["state"], iss=landed["iss"]
            )

        storage = _Stored()
        auth = OAuthClientProvider(
            server_url=RESOURCE,
            client_metadata=OAuthClientMetadata(
                client_name="SDK app",
                redirect_uris=[AnyUrl("http://127.0.0.1:33418/callback")],
                token_endpoint_auth_method="none",
            ),
            storage=storage,
            redirect_handler=redirect_handler,
            callback_handler=callback_handler,
            client_metadata_url=client_metadata_url,
        )
        http = httpx2.AsyncClient(transport=transport, base_url=ISSUER, auth=auth)
        async with (
            browser,
            http,
            Client(streamable_http_client(RESOURCE, http_client=http), mode=mode) as session,
        ):
            listed = await session.list_tools()
        assert storage.tokens is not None
        return [tool.name for tool in listed.tools], storage.tokens.access_token

    return on_app_loop(client, run)


class TestTheSdkClient:
    @pytest.mark.parametrize("mode", [LEGACY, MODERN])
    def test_it_signs_in_by_client_document_and_calls_tools_as_the_person(
        self, client: TestClient, auth_headers: dict[str, str], documents: Documents, mode: str
    ) -> None:
        url = documents.serve(
            {
                "client_id": "https://sdk.example.com/client.json",
                "client_name": "SDK app",
                "redirect_uris": ["http://127.0.0.1/callback"],
            }
        )
        viewer = person(client, auth_headers, "viewer")

        names, access_token = _sdk_sign_in(
            client, viewer, "legacy" if mode == LEGACY else mode, client_metadata_url=url
        )

        assert names == [tool.name for tool in MCP_TOOLS if tool.visible_to(UserRole.VIEWER)]
        assert (
            client.get(
                "/api/v1/projects", headers={"Authorization": f"Bearer {access_token}"}
            ).status_code
            == 403
        )
        [listed] = connections(client, auth_headers, viewer)
        assert listed["connected_app"] == {"name": "SDK app", "host": "sdk.example.com"}

    def test_it_registers_itself_when_it_has_no_document(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        admin = person(client, auth_headers, "admin")

        names, _ = _sdk_sign_in(client, admin, "legacy", client_metadata_url=None)

        assert names == [tool.name for tool in MCP_TOOLS]
        [listed] = connections(client, auth_headers, admin)
        assert listed["connected_app"] == {"name": "SDK app", "host": None}


class TestAtMcp:
    def test_an_app_s_write_names_its_connection_on_the_mcp_channel(
        self, client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        project = _project(client, auth_headers, "shop")
        _proxies(client, _connector(client, project["id"], "Static"), 3, ProxyStatus.UNHEALTHY)
        _check(client)
        editor = person(client, auth_headers)
        tokens = connect(client, editor)

        McpClient(client, tokens["access_token"]).call(
            "octoprox_mute", {"project": "shop", "key": "pool_no_routable"}
        )

        entries = client.get(f"/api/v1/audit/project/{project['id']}", headers=auth_headers).json()[
            "entries"
        ]
        [muted] = [entry for entry in entries if entry["action"] == "muted"]
        assert muted["actor"] == editor.username
        assert (muted["details"]["auth_token"], muted["details"]["channel"]) == ("Tool", "mcp")

    def test_an_app_s_requests_count_against_the_token_s_limit(
        self,
        build_app: Callable[..., FastAPI],
        auth_headers: dict[str, str],
        documents: Documents,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(api.core.rate_window, "time", Clock(WINDOW_START))
        documents.serve(APP)
        with TestClient(build_app(Role.API, mcp_requests_per_minute=2)) as client:
            tokens = connect(client, person(client, auth_headers))
            statuses = [mcp_status(client, tokens["access_token"]) for _ in range(3)]

        assert statuses == [200, 200, 429]


def _stored_connection(
    client: TestClient,
    someone: Person,
    access_for: timedelta = timedelta(hours=1),
    refresh_for: timedelta = timedelta(days=30),
) -> str:
    """A connection of the test app stored for ``someone`` as app sign-in leaves one, its tokens good for these long
    from now (negative for gone); its access token."""
    secret, token_hash, prefix = generate_token()
    now = utc_now()
    token = ApiToken(
        user_id=someone.id,
        name="Tool",
        token_hash=token_hash,
        token_prefix=prefix,
        expires_at=now + access_for,
        mcp_only=True,
        oauth_client_id=APP_ID,
        resource=RESOURCE,
        refresh_token_hash=secrets.token_hex(32),
        refresh_expires_at=now + refresh_for,
    )

    async def store() -> None:
        async with api_runtime(client).session_factory() as session:
            await ApiTokenRepository(session).create(token)
            await session.commit()

    on_app_loop(client, store)
    return secret


class TestSignInOff:
    @pytest.mark.parametrize(
        "overrides",
        [{"mcp_oauth_enabled": False}, {"public_url": "http://testserver"}],
        ids=["switched-off", "http-on-a-real-host"],
    )
    def test_its_paths_answer_json_404s_and_an_app_s_connection_is_refused(
        self,
        build_app: Callable[..., FastAPI],
        auth_headers: dict[str, str],
        overrides: dict[str, Any],
    ) -> None:
        with TestClient(build_app(Role.API, **overrides)) as client:
            secret = _stored_connection(client, person(client, auth_headers))
            refused = McpClient(client, secret).post("tools/list")
            unauthenticated = McpClient(client, None).post("tools/list")
            answers = {
                path: client.request(method, path, headers=auth_headers)
                for method, path in [
                    ("GET", "/.well-known/oauth-authorization-server"),
                    ("GET", "/.well-known/oauth-protected-resource/mcp"),
                    ("GET", "/oauth/authorize"),
                    ("POST", "/oauth/token"),
                    ("POST", "/oauth/register"),
                    ("POST", "/oauth/revoke"),
                    ("GET", "/api/v1/oauth/requests/x"),
                ]
            }

        assert (refused.status_code, refused.json()["error_description"]) == (401, APP_SIGN_IN_OFF)
        assert "resource_metadata" not in unauthenticated.headers["www-authenticate"]
        assert {path: (a.status_code, a.json()["detail"]) for path, a in answers.items()} == {
            "/.well-known/oauth-authorization-server": (404, "Not Found"),
            "/.well-known/oauth-protected-resource/mcp": (404, "Not Found"),
            "/oauth/authorize": (404, "App sign-in is off on this install"),
            "/oauth/token": (404, "App sign-in is off on this install"),
            "/oauth/register": (404, "App sign-in is off on this install"),
            "/oauth/revoke": (404, "App sign-in is off on this install"),
            "/api/v1/oauth/requests/x": (404, "App sign-in is off on this install"),
        }

    def test_with_mcp_off_the_consent_api_answers_404(
        self, build_app: Callable[..., FastAPI], auth_headers: dict[str, str]
    ) -> None:
        with TestClient(build_app(Role.API, mcp_enabled=False)) as client:
            response = client.get("/api/v1/oauth/requests/x", headers=auth_headers)

        assert (response.status_code, response.json()["detail"]) == (
            404,
            "App sign-in is off on this install",
        )

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""App sign-in's models: which client ids are documents, what a document and a registration may name, the answer a
sign-in redirects with, and the tools the consent page lists."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from api.models.mcp_catalogue import MCP_TOOLS
from api.models.oauth import ClientDocument, ClientRegistration, ConsentRequest, ConsentView
from api.models.user import User, UserRole

# ChatGPT's client document as chatgpt.com serves it (2026-11-28): it asks for private_key_jwt.
CHATGPT_DOCUMENT: dict[str, Any] = {
    "client_id": "https://chatgpt.com/oauth/client.json",
    "client_uri": "https://chatgpt.com/",
    "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
    "token_endpoint_auth_method": "private_key_jwt",
    "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
    "grant_types": [
        "authorization_code",
        "refresh_token",
        "urn:ietf:params:oauth:grant-type:jwt-bearer",
    ],
    "response_types": ["code"],
    "client_name": "ChatGPT",
    "logo_uri": "https://persistent.oaistatic.com/sonic/misc/openai-logo.png",
    "token_endpoint_auth_signing_alg": "RS256",
    "jwks_uri": "https://chatgpt.com/oauth/jwks.json",
}
# Claude Code's, as claude.ai serves it: loopback redirects without a port.
CLAUDE_CODE_DOCUMENT: dict[str, Any] = {
    "client_id": "https://claude.ai/oauth/claude-code-client-metadata",
    "client_name": "Claude Code",
    "client_uri": "https://claude.ai",
    "redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"],
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "token_endpoint_auth_method": "none",
}


class TestClientDocumentUrls:
    @pytest.mark.parametrize(
        "client_id",
        [
            "https://chatgpt.com/oauth/client.json",
            "https://claude.ai/oauth/claude-code-client-metadata",
            "https://app.example.com:443/client",
        ],
    )
    def test_https_urls_with_a_path_are_documents(self, client_id: str) -> None:
        assert ClientDocument.is_document_url(client_id)

    @pytest.mark.parametrize(
        "client_id",
        [
            "3f1c9a2e-0000-4000-8000-000000000000",
            "http://app.example.com/client",
            "https://app.example.com:8443/client",
            "https://app.example.com/",
            "https://app.example.com",
            "https://app.example.com/client?x=1",
            "https://app.example.com/client#x",
            "https://user@app.example.com/client",
            "https://app.example.com/a/../client",
            "https://app.example.com/./client",
            "https://app.example.com/" + "x" * 500,
        ],
    )
    def test_anything_else_is_not(self, client_id: str) -> None:
        assert not ClientDocument.is_document_url(client_id)


class TestClientDocuments:
    def test_chatgpt_s_document_names_its_app_and_redirect(self) -> None:
        document = ClientDocument.of(CHATGPT_DOCUMENT["client_id"], CHATGPT_DOCUMENT)

        assert (document.client_name, document.redirect_uris) == (
            "ChatGPT",
            ["https://chatgpt.com/connector_platform_oauth_redirect"],
        )

    def test_only_https_and_loopback_redirects_are_kept(self) -> None:
        url = "https://app.example.com/client"
        data = {
            "client_id": url,
            "redirect_uris": [
                "https://app.example.com/cb",
                "http://127.0.0.1/cb",
                "http://app.example.com/cb",
                "cursor://x/cb",
                7,
            ],
        }

        assert ClientDocument.of(url, data).redirect_uris == [
            "https://app.example.com/cb",
            "http://127.0.0.1/cb",
        ]

    def test_a_missing_name_is_the_host_and_a_long_one_is_cut(self) -> None:
        url = "https://app.example.com/client"

        assert ClientDocument.of(
            url, {"client_id": url, "redirect_uris": ["https://a.example/cb"]}
        ).client_name == ("app.example.com")
        long = ClientDocument.of(
            url,
            {
                "client_id": url,
                "client_name": "A\n" + "b" * 200,
                "redirect_uris": ["https://a.example/cb"],
            },
        )
        assert long.client_name == ("A " + "b" * 200)[:100]

    @pytest.mark.parametrize(
        ("data", "reason"),
        [
            ([], "not a JSON object"),
            (
                {**CLAUDE_CODE_DOCUMENT, "client_id": "https://evil.example/client"},
                "client_id is not the URL",
            ),
            (
                {
                    **CLAUDE_CODE_DOCUMENT,
                    "redirect_uris": ["http://evil.example/cb", "javascript:alert(1)"],
                },
                "no https",
            ),
            ({**CLAUDE_CODE_DOCUMENT, "redirect_uris": None}, "no https"),
        ],
    )
    def test_a_document_that_cannot_stand_is_refused(self, data: object, reason: str) -> None:
        with pytest.raises(ValueError, match=reason):
            ClientDocument.of(CLAUDE_CODE_DOCUMENT["client_id"], data)


class TestRegistrations:
    def test_https_loopback_and_an_app_s_own_scheme_may_be_named(self) -> None:
        uris = [
            "https://app.example.com/cb",
            "http://127.0.0.1:3000/cb",
            "http://[::1]/cb",
            "cursor://anysphere.cursor/cb",
            "com.example.app:/cb",
        ]

        assert ClientRegistration(redirect_uris=uris).redirect_uris == uris

    @pytest.mark.parametrize(
        "uri",
        [
            "javascript:alert(1)",
            " JavaScript:alert(1)",
            "data:text/html,x",
            "http://evil.example/cb",
            "file:///etc/passwd",
            "https://app.example.com/cb#x",
        ],
    )
    def test_a_redirect_a_browser_would_act_on_itself_is_refused(self, uri: str) -> None:
        with pytest.raises(ValidationError, match="redirect URI"):
            ClientRegistration(redirect_uris=[uri])

    @pytest.mark.parametrize(
        "fields",
        [
            {"redirect_uris": []},
            {"redirect_uris": [f"https://app.example.com/{n}" for n in range(6)]},
            {"redirect_uris": ["https://app.example.com/" + "x" * 512]},
            {"redirect_uris": ["https://app.example.com/cb"], "client_name": "x" * 101},
            {"redirect_uris": ["https://app.example.com/cb"], "software_id": "x" * 256},
            {"redirect_uris": ["https://app.example.com/cb"], "software_version": "x" * 65},
        ],
    )
    def test_names_and_redirects_are_bounded(self, fields: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            ClientRegistration(**fields)

    def test_it_reaches_the_library_as_a_public_client_whatever_it_asked(self) -> None:
        registration = ClientRegistration.model_validate(
            {
                "redirect_uris": ["https://app.example.com/cb"],
                "client_name": "Tool",
                "token_endpoint_auth_method": "client_secret_post",
                "scope": "mcp",
            }
        )

        assert json.loads(registration.as_public()) == {
            "redirect_uris": ["https://app.example.com/cb"],
            "client_name": "Tool",
            "scope": "mcp",
            "token_endpoint_auth_method": "none",
        }


def _request(redirect_uri: str, state: str | None = "s1") -> ConsentRequest:
    return ConsentRequest(
        client_id="https://app.example.com/client",
        client_name="Tool",
        client_host="app.example.com",
        redirect_uri=redirect_uri,
        redirect_uri_provided_explicitly=True,
        state=state,
        code_challenge="challenge",
        resource="https://proxy.example.com/mcp",
        nonce_hash=ConsentRequest.digest("nonce"),
    )


class TestConsentRequests:
    def test_the_answer_keeps_the_app_s_query_and_adds_state_and_issuer(self) -> None:
        answer = _request("https://app.example.com/cb?tenant=a").answer(
            "https://proxy.example.com", code="c0de"
        )

        assert (
            answer
            == "https://app.example.com/cb?tenant=a&code=c0de&state=s1&iss=https%3A%2F%2Fproxy.example.com"
        )

    def test_an_answer_without_state_carries_none(self) -> None:
        answer = _request("http://127.0.0.1:5000/cb", state=None).answer(
            "http://localhost", error="access_denied"
        )

        assert answer == "http://127.0.0.1:5000/cb?error=access_denied&iss=http%3A%2F%2Flocalhost"

    def test_only_the_browser_holding_the_nonce_started_it(self) -> None:
        request = _request("https://app.example.com/cb")

        assert (
            request.started_by("nonce"),
            request.started_by("other"),
            request.started_by(None),
        ) == (True, False, False)

    @pytest.mark.parametrize("role", list(UserRole))
    def test_the_consent_page_lists_the_tools_the_role_allows(self, role: UserRole) -> None:
        view = ConsentView.of(
            _request("https://app.example.com/cb"), User(username="alice", role=role), 30
        )

        assert [tool.name for tool in view.tools] == [
            tool.name for tool in MCP_TOOLS if tool.visible_to(role)
        ]
        assert (
            view.app,
            view.host,
            view.redirect_to,
            view.username,
            view.role,
            view.connected_days,
        ) == ("Tool", "app.example.com", "https://app.example.com", "alice", role, 30)

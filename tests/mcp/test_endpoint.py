# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""``/mcp``: methods, Origin, the limits before any token lookup, the token the caller is resolved from, both protocol
paths, the SDK's client, and the switch that turns it off."""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import redis.exceptions as redis_errors
from fastapi import FastAPI
from mcp import Client
from mcp.shared.exceptions import MCPError
from starlette.testclient import TestClient

import api.models.auth
from api import __version__
from api.core import utc_now
from api.core.api_tokens import TOKEN_PREFIX
from api.core.auth import APP_SIGN_IN_OFF, MCP_ONLY_REFUSAL
from api.core.rate_window import FixedWindow
from api.core.roles import Role
from api.mcp.endpoint import REFUSED_PER_MINUTE
from api.models.mcp_catalogue import MCP_TOOLS
from api.models.user import UserRole
from tests.conftest import Clock, statements_by_session
from tests.mcp.conftest import LEGACY, MODERN, McpClient, Tokens, issue_token, sdk_session
from tests.mcp.test_oauth import Person, _stored_connection
from tests.routes.test_auth import HookRecorder

REPO = Path(__file__).resolve().parents[2]
# The names of the tools a viewer sees, in the order tools/list shows them.
VIEWER_TOOLS = [tool.name for tool in MCP_TOOLS if tool.visible_to(UserRole.VIEWER)]
# Epoch seconds at the start of a minute: one rate window for a whole test, whenever it runs.
WINDOW_START = 1_800_000_000.0


def _refused(response: Any) -> tuple[int, str]:
    """A 401's status and reason, in the MCP library's shape and challenge."""
    body = response.json()
    assert body["error"] == "invalid_token", body
    assert response.headers["www-authenticate"] == (
        f'Bearer error="invalid_token", error_description="{body["error_description"]}"'
    )
    return response.status_code, body["error_description"]


def _too_many(response: Any) -> tuple[int, str, str]:
    """A 429's status, JSON-RPC error message and Retry-After."""
    body = response.json()
    assert (body["jsonrpc"], body["id"], body["error"]["code"]) == ("2.0", None, -32000), body
    return response.status_code, body["error"]["message"], response.headers["retry-after"]


def _detail(response: Any) -> tuple[int, str]:
    assert response.headers["content-type"].startswith("application/json")
    return response.status_code, response.json()["detail"]


class TestMethods:
    @pytest.mark.parametrize("method", ["GET", "DELETE", "PUT", "HEAD"])
    def test_only_post_is_served(
        self, async_client: TestClient, tokens: Tokens, method: str
    ) -> None:
        """A GET would be held open as an event stream on a stateless server, and the web UI must not take it."""
        response = async_client.request(
            method, "/mcp", headers={"Authorization": f"Bearer {tokens.viewer}"}
        )

        assert response.status_code == 405
        assert response.headers["allow"] == "POST"
        if method != "HEAD":
            assert response.json() == {"detail": "Method Not Allowed"}


class TestOrigin:
    @pytest.mark.parametrize(
        "origin",
        [
            None,
            # A CORS origin of the test settings (the Vite dev server), and the public URL's.
            "http://localhost:5173",
            "http://testserver",
        ],
    )
    def test_an_allowed_origin_or_none_is_served(
        self, async_client: TestClient, tokens: Tokens, origin: str | None
    ) -> None:
        extra = {"Origin": origin} if origin else {}

        assert McpClient(async_client, tokens.viewer).post("tools/list", **extra).status_code == 200

    def test_another_origin_is_refused_before_the_token_is_read(
        self, async_client: TestClient, tokens: Tokens
    ) -> None:
        response = McpClient(async_client, tokens.viewer).post(
            "tools/list", Origin="https://evil.example"
        )

        assert _detail(response) == (
            403,
            "This origin may not call /mcp: add it to OCTOPROX_CORS_ORIGINS",
        )
        assert "access-control-allow-origin" not in response.headers

    def test_a_client_in_a_browser_at_a_cors_origin_can_read_the_challenge_and_the_wait(
        self,
        build_app: Callable[..., FastAPI],
        auth_headers: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Such as MCP Inspector: where to sign in on a 401, and how long to wait on a 429."""
        monkeypatch.setattr("api.core.rate_window.time", Clock(WINDOW_START))
        browser = {"Origin": "http://localhost:5173"}
        with TestClient(build_app(Role.API, mcp_requests_per_minute=1)) as client:
            token = issue_token(client, auth_headers, "viewer")
            challenged = McpClient(client, None).post("tools/list", **browser)
            refused = McpClient(client, "octo_unknown").post("tools/list", **browser)
            assert McpClient(client, token).post("tools/list", **browser).status_code == 200
            limited = McpClient(client, token).post("tools/list", **browser)

        for response, status in [(challenged, 401), (refused, 401), (limited, 429)]:
            exposed = {
                name.strip().lower()
                for name in response.headers["access-control-expose-headers"].split(",")
            }
            assert response.status_code == status
            assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
            assert {"www-authenticate", "retry-after"} <= exposed


class TestCaller:
    def test_a_viewer_s_mcp_only_token_is_served(
        self, async_client: TestClient, tokens: Tokens
    ) -> None:
        response = McpClient(async_client, tokens.viewer).post("tools/list")

        assert response.status_code == 200
        assert response.headers["x-request-id"]
        assert response.headers["x-octoprox-version"] == __version__

    @pytest.mark.parametrize(
        "sent", [{}, {"Authorization": "Basic dXNlcjpwYXNz"}], ids=["none", "basic"]
    )
    def test_no_bearer_is_challenged_with_no_error_and_without_a_lookup(
        self, async_client: TestClient, sent: dict[str, str]
    ) -> None:
        """RFC 6750 section 3.1: a request that carries no bearer gets no error code. App sign-in is off here."""
        with statements_by_session() as statements:
            response = McpClient(async_client, None).post("tools/list", **sent)

        assert (response.status_code, response.headers["www-authenticate"]) == (401, "Bearer")
        assert response.json() == {"detail": "Authentication required"}
        assert not statements

    def test_every_token_but_a_live_mcp_only_one_is_refused(
        self,
        async_client: TestClient,
        auth_headers: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        full = issue_token(async_client, auth_headers, "admin", mcp_only=False)
        revoked_account, revoked = self._issued(async_client, auth_headers)
        disabled_account, disabled = self._issued(async_client, auth_headers)
        _, expiring = self._issued(async_client, auth_headers, expires_in_days=1)
        revoke = f"/api/v1/users/{revoked_account['id']}/tokens/{revoked['api_token']['id']}"
        assert async_client.delete(revoke, headers=auth_headers).status_code == 204
        assert (
            async_client.patch(
                f"/api/v1/users/{disabled_account['id']}",
                json={"is_active": False},
                headers=auth_headers,
            ).status_code
            == 200
        )
        session_jwt = auth_headers["Authorization"].removeprefix("Bearer ")
        refusals = {
            "session JWT": (session_jwt, "Use a token made for AI assistants (MCP only)"),
            "full token": (full, "Use a token made for AI assistants (MCP only)"),
            "unknown": (TOKEN_PREFIX + "x" * 43, "Invalid or expired token"),
            "revoked": (revoked["token"], "Invalid or expired token"),
            "disabled user": (disabled["token"], "Account is disabled"),
        }

        for case, (token, reason) in refusals.items():
            assert _refused(McpClient(async_client, token).post("tools/list")) == (401, reason), (
                case
            )
        # Two days later, as the token model sees the clock.
        monkeypatch.setattr(api.models.auth, "utc_now", lambda: utc_now() + timedelta(days=2))
        expired = McpClient(async_client, expiring["token"]).post("tools/list")
        assert _refused(expired) == (401, "Invalid or expired token")

    def test_a_full_token_refused_at_mcp_shows_no_use(
        self, async_client: TestClient, auth_headers: dict[str, str]
    ) -> None:
        account, created = self._issued(async_client, auth_headers, mcp_only=False)

        assert _refused(McpClient(async_client, created["token"]).post("tools/list"))[0] == 401
        [token] = async_client.get(
            f"/api/v1/users/{account['id']}/tokens", headers=auth_headers
        ).json()["tokens"]
        assert token["last_used_at"] is None

    def test_one_lookup_per_request_with_the_first_use_told(
        self,
        app_with_lifespan: FastAPI,
        auth_headers: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        hooks = HookRecorder.install(app_with_lifespan, monkeypatch)
        with TestClient(app_with_lifespan) as client:
            account, created = self._issued(client, auth_headers)
            mcp = McpClient(client, created["token"])

            with statements_by_session() as statements:
                mcp.initialize()
                mcp.tools()
                mcp.tools()

        reads = [
            statement
            for seen in statements.values()
            for statement in seen
            if "api_tokens" in statement[1]
        ]
        token_with_user, stamp = ("SELECT", ("api_tokens", "users")), ("UPDATE", ("api_tokens",))
        assert reads == [token_with_user, stamp, token_with_user, token_with_user]
        assert hooks.told("token_first_used") == [
            ("token_first_used", {"token": "t", "user": account["username"]})
        ]

    @staticmethod
    def _issued(
        client: TestClient, admin: dict[str, str], **token: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """A new service account, and the token (MCP-only unless ``token`` says) issued to it as created."""
        account = client.post(
            "/api/v1/users/service-accounts",
            json={"username": f"assistant-{uuid4().hex[:8]}"},
            headers=admin,
        ).json()
        created = client.post(
            f"/api/v1/users/{account['id']}/tokens",
            json={"name": "t", "mcp_only": True, **token},
            headers=admin,
        )
        assert created.status_code == 201, created.text
        return account, created.json()


class TestProtocolPaths:
    def test_the_2025_handshake_path(self, async_client: TestClient, tokens: Tokens) -> None:
        mcp = McpClient(async_client, tokens.viewer, LEGACY)

        initialized = mcp.initialize()
        assert initialized["protocolVersion"] == LEGACY
        assert initialized["serverInfo"]["name"] == "octoprox"
        assert initialized["serverInfo"]["version"] == __version__
        assert "tools" in initialized["capabilities"]
        assert [tool["name"] for tool in mcp.tools()] == VIEWER_TOOLS
        called = mcp.call("octoprox_ip", {"ip": "203.0.113.9"})
        assert called["isError"] is False and called["structuredContent"]["ip"] == "203.0.113.9"

    def test_the_2026_stateless_path(self, async_client: TestClient, tokens: Tokens) -> None:
        mcp = McpClient(async_client, tokens.viewer, MODERN)

        discovered = mcp.initialize()
        assert MODERN in discovered["supportedVersions"]
        assert "tools" in discovered["capabilities"]
        assert [tool["name"] for tool in mcp.result("tools/list")["tools"]] == VIEWER_TOOLS
        called = mcp.call("octoprox_ip", {"ip": "203.0.113.9"})
        assert called["isError"] is False and called["structuredContent"]["ip"] == "203.0.113.9"

    def test_the_tool_list_may_be_kept_five_minutes_for_its_caller_on_the_2026_path(
        self, async_client: TestClient, tokens: Tokens
    ) -> None:
        modern = McpClient(async_client, tokens.viewer, MODERN).result("tools/list")
        legacy = McpClient(async_client, tokens.viewer, LEGACY).result("tools/list")

        assert (modern["ttlMs"], modern["cacheScope"]) == (300_000, "private")
        assert "ttlMs" not in legacy

    @pytest.mark.parametrize(
        ("protocol", "method", "params", "code", "status"),
        [
            (LEGACY, "no/such/method", {}, -32601, 200),
            (MODERN, "no/such/method", {}, -32601, 404),
            (
                LEGACY,
                "tools/call",
                {"name": "octoprox_ip", "arguments": "not an object"},
                -32602,
                200,
            ),
            (
                MODERN,
                "tools/call",
                {"name": "octoprox_ip", "arguments": "not an object"},
                -32602,
                400,
            ),
        ],
    )
    def test_a_json_rpc_error_comes_with_its_path_s_status(
        self,
        async_client: TestClient,
        tokens: Tokens,
        protocol: str,
        method: str,
        params: dict[str, Any],
        code: int,
        status: int,
    ) -> None:
        response = McpClient(async_client, tokens.viewer, protocol).post(
            method, params, name=params.get("name")
        )

        assert response.status_code == status
        assert response.json()["error"]["code"] == code

    def test_a_header_that_disagrees_with_the_body_is_refused(
        self, async_client: TestClient, tokens: Tokens
    ) -> None:
        mcp = McpClient(async_client, tokens.viewer, MODERN)

        call = {"name": "octoprox_ip", "arguments": {"ip": "203.0.113.9"}}
        response = mcp.post("tools/call", call, name="octoprox_ip", **{"Mcp-Method": "tools/list"})

        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32020

    @pytest.mark.parametrize("mode", ["legacy", MODERN, "auto"])
    def test_the_sdk_client_lists_and_calls(
        self, async_client: TestClient, tokens: Tokens, mode: str
    ) -> None:
        async def use(session: Client) -> tuple[str | None, list[str], Any]:
            listed = await session.list_tools()
            called = await session.call_tool("octoprox_ip", {"ip": "203.0.113.9"})
            return session.protocol_version, [tool.name for tool in listed.tools], called

        version, names, called = sdk_session(async_client, tokens.viewer, mode, use)

        assert version == (LEGACY if mode == "legacy" else MODERN)
        assert names == VIEWER_TOOLS
        assert called.is_error is False
        assert called.structured_content["ip"] == "203.0.113.9"


class TestLifespans:
    def test_each_lifespan_of_one_app_serves(
        self, app_with_lifespan: FastAPI, auth_headers: dict[str, str]
    ) -> None:
        """The SDK's session manager runs once: each lifespan starts one of its own."""
        with TestClient(app_with_lifespan) as client:
            token = issue_token(client, auth_headers, "viewer")
            assert McpClient(client, token).post("tools/list").status_code == 200
        with TestClient(app_with_lifespan) as client:
            assert McpClient(client, token).post("tools/list").status_code == 200


class TestRateLimit:
    def test_each_token_gets_its_minute_across_apps_before_any_lookup(
        self,
        build_app: Callable[..., FastAPI],
        auth_headers: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("api.core.rate_window.time", Clock(WINDOW_START))
        with TestClient(build_app(Role.API, mcp_requests_per_minute=2)) as first:
            limited = issue_token(first, auth_headers, "viewer")
            other = issue_token(first, auth_headers, "viewer")
            full = issue_token(first, auth_headers, "admin", mcp_only=False)
            assert [McpClient(first, limited).post("tools/list").status_code for _ in range(2)] == [
                200,
                200,
            ]

        with TestClient(build_app(Role.API, mcp_requests_per_minute=2)) as second:
            with statements_by_session() as statements:
                refused = McpClient(second, limited).post("tools/list")
            assert _too_many(refused) == (
                429,
                "Too many requests from this token: 2 a minute. Try again in 60 s.",
                "60",
            )
            assert not statements
            assert McpClient(second, other).post("tools/list").status_code == 200
            # REST has no limit.
            rest = [
                second.get("/api/v1/projects", headers={"Authorization": f"Bearer {full}"})
                for _ in range(4)
            ]
            assert [response.status_code for response in rest] == [200] * 4

    def test_the_sdk_client_shows_the_limit_s_message(
        self,
        build_app: Callable[..., FastAPI],
        auth_headers: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("api.core.rate_window.time", Clock(WINDOW_START))
        with TestClient(build_app(Role.API, mcp_requests_per_minute=1)) as client:
            token = issue_token(client, auth_headers, "viewer")
            assert McpClient(client, token, MODERN).post("tools/list").status_code == 200

            async def use(session: Client) -> Any:
                return await session.list_tools()

            message = "Too many requests from this token: 1 a minute. Try again in 60 s."
            refused = pytest.RaisesExc(
                MCPError, check=lambda exc: (exc.error.code, exc.error.message) == (-32000, message)
            )
            # The client's task groups carry it out.
            with pytest.RaisesGroup(refused, flatten_subgroups=True):
                sdk_session(client, token, MODERN, use)

    def test_a_source_whose_bearers_keep_naming_no_token_is_answered_without_a_lookup(
        self,
        build_app: Callable[..., FastAPI],
        auth_headers: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Guesses, and a revoked token, whose row is gone."""
        monkeypatch.setattr("api.core.rate_window.time", Clock(WINDOW_START))
        # Behind a balancer the install trusts, which names each client.
        app = build_app(Role.API, geo_echo_trusted_proxies=["10.0.0.0/8"])
        with TestClient(app, client=("10.0.0.1", 50000)) as client:
            token = issue_token(client, auth_headers, "viewer")
            account, revoked = TestCaller._issued(client, auth_headers)
            revoke = f"/api/v1/users/{account['id']}/tokens/{revoked['api_token']['id']}"
            assert client.delete(revoke, headers=auth_headers).status_code == 204
            guessing, other = (
                {"X-Forwarded-For": "198.51.100.7"},
                {"X-Forwarded-For": "198.51.100.8"},
            )
            guesses = [
                TOKEN_PREFIX + secrets.token_urlsafe(32) for _ in range(REFUSED_PER_MINUTE - 1)
            ]
            for guess in [*guesses, revoked["token"]]:
                bad = McpClient(client, guess).post("tools/list", **guessing)
                assert _refused(bad) == (401, "Invalid or expired token")

            with statements_by_session() as statements:
                blocked = McpClient(client, token).post("tools/list", **guessing)
            assert _too_many(blocked) == (
                429,
                "Too many refused tokens from this address. Try again in 60 s.",
                "60",
            )
            assert not statements
            assert McpClient(client, token).post("tools/list", **other).status_code == 200

    def test_tokens_that_exist_never_count_against_their_source(
        self,
        build_app: Callable[..., FastAPI],
        auth_headers: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A hosted app's users share its few addresses: their expired, disabled, misplaced or switched-off tokens are
        no guesses, however many come."""
        monkeypatch.setattr("api.core.rate_window.time", Clock(WINDOW_START))
        app = build_app(Role.API, geo_echo_trusted_proxies=["10.0.0.0/8"])
        with TestClient(app, client=("10.0.0.1", 50000)) as client:
            live = issue_token(client, auth_headers, "viewer")
            full = issue_token(client, auth_headers, "admin", mcp_only=False)
            disabled_account, disabled = TestCaller._issued(client, auth_headers)
            expiring_account, expiring = TestCaller._issued(client, auth_headers, expires_in_days=1)
            assert (
                client.patch(
                    f"/api/v1/users/{disabled_account['id']}",
                    json={"is_active": False},
                    headers=auth_headers,
                ).status_code
                == 200
            )
            # App sign-in is off here: the public URL is plain http on a real host.
            owner = Person(expiring_account["id"], expiring_account["username"], {})
            connection = _stored_connection(client, owner, access_for=timedelta(days=3))
            # Two days later, as the token model sees the clock.
            monkeypatch.setattr(api.models.auth, "utc_now", lambda: utc_now() + timedelta(days=2))
            shared = {"X-Forwarded-For": "198.51.100.7"}
            refused = [expiring["token"], disabled["token"], full, connection] * (
                REFUSED_PER_MINUTE // 4 + 2
            )
            reasons = [
                _refused(McpClient(client, token).post("tools/list", **shared)) for token in refused
            ]
            served = McpClient(client, live).post("tools/list", **shared)

        assert set(reasons) == {
            (401, "Invalid or expired token"),
            (401, "Account is disabled"),
            (401, MCP_ONLY_REFUSAL),
            (401, APP_SIGN_IN_OFF),
        }
        assert len(reasons) > REFUSED_PER_MINUTE
        assert served.status_code == 200

    def test_a_redis_that_does_not_answer_refuses_as_for_rest(
        self, async_client: TestClient, tokens: Tokens, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def unreachable(window: FixedWindow, redis: Any, **fields: Any) -> int | None:
            raise redis_errors.ConnectionError("Redis went away")

        monkeypatch.setattr(FixedWindow, "hit", unreachable)
        response = McpClient(async_client, tokens.viewer).post("tools/list")

        assert _detail(response) == (503, "Redis cannot be reached; try again shortly")
        assert response.headers["retry-after"] == "5"


class TestTurnedOff:
    def test_mcp_and_the_paths_around_it_answer_json_404s(
        self, build_app: Callable[..., FastAPI]
    ) -> None:
        with TestClient(build_app(Role.API, mcp_enabled=False)) as client:
            assert _detail(client.post("/mcp", json={})) == (
                404,
                "MCP is turned off on this install",
            )
            assert _detail(client.get("/mcp")) == (404, "MCP is turned off on this install")
            assert _detail(client.get("/.well-known/oauth-protected-resource/mcp")) == (
                404,
                "Not Found",
            )
            assert _detail(client.post("/oauth/token")) == (
                404,
                "App sign-in is off on this install",
            )

    def test_the_mcp_library_is_never_imported(self) -> None:
        """In a fresh interpreter: the other tests here import it."""
        check = (
            "import sys\n"
            "import api.main\n"
            "loaded = sorted(name for name in sys.modules if name == 'mcp' or name.startswith(('mcp.', 'api.mcp')))\n"
            "assert api.main.app.state.settings.mcp_enabled is False\n"
            "print(loaded)\n"
        )
        env = {**os.environ, "OCTOPROX_MCP_ENABLED": "false", "OCTOPROX_ROLE": "api"}

        result = subprocess.run(
            [sys.executable, "-c", check],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == "[]"

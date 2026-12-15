# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The app of every role, booted as its process boots it: what each serves, its ops endpoints, the api's jobs, and the web UI's files.

Each app runs its real node through the ``TestClient``'s lifespan on the test containers; the internal token guard and
the web UI's file serving are checked on apps that need no node.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterable
from pathlib import Path

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient

from api import __version__
from api.core.config import Settings
from api.core.roles import JobKind, Role
from api.db.redis import RedisClient
from api.feed.codec import internal_token
from api.jobs.queue import JobQueue
from api.main import create_app
from api.routes import internal
from tests.conftest import api_runtime, on_app_loop, queued_job_keys
from tests.geo.test_echo import h3_request, http3_settings
from tests.geo.test_readers import MAXMIND_RECORD, write_mmdb

# Short enough that an ``all`` process compiles and publishes its first feed within a second.
FAST = {"feed_compile_interval": 0.1}


def wait_ready(client: TestClient, timeout: float = 15.0) -> httpx.Response:
    """``/ready`` once it answers 200; fails with the last reasons when it never does."""
    deadline = time.monotonic() + timeout
    while True:
        response = client.get("/ready")
        if response.status_code == 200 or time.monotonic() > deadline:
            assert response.status_code == 200, response.json()
            return response
        time.sleep(0.05)


class TestEveryRoleBoots:
    @pytest.mark.parametrize("role", [Role.API, Role.CONTROLLER, Role.WORKER, Role.ALL])
    def test_answers_its_ops_endpoints(self, build_app: Callable[..., FastAPI], role: Role) -> None:
        with TestClient(build_app(role, **FAST)) as client:
            assert client.get("/live").json() == {"status": "alive"}
            assert wait_ready(client).json() == {"status": "ready", "role": role.value, "reasons": []}
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json() == {
                "status": "healthy",
                "role": role.value,
                "instance": client.app.state.node.instance_id,  # type: ignore[attr-defined]
                "version": __version__,
            }
            metrics = client.get("/metrics")
            assert metrics.status_code == 200
            assert f'octoprox_ready{{role="{role.value}"}} 1.0' in metrics.text

    @pytest.mark.parametrize("role", [Role.CONTROLLER, Role.WORKER, Role.GATEWAY])
    def test_a_role_without_the_api_serves_ops_only(self, build_app: Callable[..., FastAPI], role: Role) -> None:
        app = build_app(role, **FAST)
        paths = {context.path for context in iter_route_contexts(app.routes)}
        assert {"/live", "/ready", "/health", "/metrics"} <= paths
        assert not any(path.startswith(("/api/", "/internal/", "/echo")) for path in paths)
        # Nor AI assistant access: these roles never load the MCP library.
        assert not any(path.startswith(("/mcp", "/oauth/", "/.well-known/")) for path in paths)
        # No web UI either: nothing answers an unknown path.
        assert "/{full_path:path}" not in paths

    def test_api_and_all_serve_the_admin_api_echo_and_internal_endpoints(self, test_settings: Settings) -> None:
        for role in (Role.API, Role.ALL):
            app = create_app(test_settings.model_copy(update={"role": role}))
            paths = {context.path for context in iter_route_contexts(app.routes)}
            assert {"/live", "/ready", "/health", "/metrics", "/echo", "/api/v1/projects"} <= paths, role

    def test_a_gateway_without_a_feed_is_unready(self, build_app: Callable[..., FastAPI]) -> None:
        """Readiness is the runtimes': a gateway that has applied no feed yet must not take traffic."""
        # A secret no controller publishes under, so whatever feed Redis holds does not verify.
        app = build_app(Role.GATEWAY, internal_secret="a-gateway-nobody-feeds", **FAST)
        with TestClient(app) as client:
            assert client.get("/live").status_code == 200
            ready = client.get("/ready")
            assert ready.status_code == 503
            assert ready.json() == {"status": "unready", "role": "gateway", "reasons": ["gateway: feed not applied yet"]}
            health = client.get("/health")
            assert health.status_code == 503
            assert health.json()["status"] == "unhealthy"
            assert health.json()["reasons"] == ["gateway: feed not applied yet"]
            assert 'octoprox_ready{role="gateway"} 0.0' in client.get("/metrics").text

    def test_echo_serves_echo_and_its_ops_endpoints(self, build_app: Callable[..., FastAPI], tmp_path: Path) -> None:
        db = write_mmdb(tmp_path / "city.mmdb", "GeoLite2-City", {"81.2.69.0/24": MAXMIND_RECORD})
        app = build_app(Role.ECHO, geo_databases=[{"path": str(db)}], geo_echo_trusted_proxies=["127.0.0.0/8"])
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            forwarded = client.get("/echo", headers={"X-Forwarded-For": "81.2.69.160"}).json()
            assert forwarded["ip"] == "81.2.69.160" and forwarded["country"] == "GB" and forwarded["city"] == "London"
            # Every line is read: a balancer's own line after the client's forged one, as HAProxy adds it, or one
            # line the balancer appended to.
            lines = [("X-Forwarded-For", "203.0.113.66"), ("X-Forwarded-For", "198.51.100.7")]
            assert client.get("/echo", headers=lines).json()["ip"] == "198.51.100.7"
            appended = {"X-Forwarded-For": "203.0.113.66, 198.51.100.7"}
            assert client.get("/echo", headers=appended).json()["ip"] == "198.51.100.7"
            assert client.get("/echo?nonce=n1").json()["nonce"] == "n1"

            assert client.get("/live").status_code == 200
            assert wait_ready(client).json() == {"status": "ready", "role": "echo", "reasons": []}
            assert client.get("/health").json()["role"] == "echo"
            metrics = client.get("/metrics").text
            assert 'octoprox_ready{role="echo"} 1.0' in metrics
            assert client.get("/api/v1/projects").status_code == 404
            # No HTTP/3 echo runs, and the answers say so.
            assert client.get("/echo").headers["alt-svc"] == "clear"

    def test_echo_also_answers_over_http3_and_advertises_it(
        self, build_app: Callable[..., FastAPI], tmp_path: Path
    ) -> None:
        db = write_mmdb(tmp_path / "city.mmdb", "GeoLite2-City", {"127.0.0.0/8": MAXMIND_RECORD})
        http3 = http3_settings(tmp_path)
        port = http3["geo_echo_http3_port"]
        app = build_app(
            Role.ECHO, geo_databases=[{"path": str(db)}], geo_echo_http3_advertise="echo.example.com:443", **http3
        )
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            assert client.get("/echo").headers["alt-svc"] == 'h3="echo.example.com:443"; ma=3600'

            answer = asyncio.run(h3_request(port, "/echo?nonce=n1", trusting=tmp_path / "echo.crt"))

            assert answer.status == 200
            assert answer.headers["alt-svc"] == 'h3="echo.example.com:443"; ma=3600'
            body = answer.json()
            assert (body["ip"], body["country"], body["nonce"]) == ("127.0.0.1", "GB", "n1")


class NotedQueue(JobQueue):
    """A job queue that notes each publish, kind and keys, before it publishes."""

    def __init__(self, redis_client: RedisClient) -> None:
        super().__init__(redis_client)
        self.published: list[tuple[JobKind, list[str]]] = []

    async def publish(self, kind: JobKind, keys: Iterable[str]) -> int:
        keys = list(keys)
        self.published.append((kind, keys))
        return await super().publish(kind, keys)


class TestApiJobs:
    def test_the_routes_ask_for_jobs_on_the_api_runtime_s_queue(
        self, build_app: Callable[..., FastAPI], auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The services the routes call publish on the queue the runtime holds."""
        with TestClient(build_app(Role.API, **FAST), headers=auth_headers) as client:
            runtime = api_runtime(client)
            noted = NotedQueue(runtime.redis_client)
            monkeypatch.setattr(runtime.jobs, "publish", noted.publish)

            response = client.post("/api/v1/geo/reattribute", json={})

            assert response.status_code == 202
            assert noted.published == [(JobKind.REATTRIBUTE, ["all"])]
            assert on_app_loop(client, queued_job_keys, runtime.redis_client, JobKind.REATTRIBUTE) == ["all"]


class TestInternalToken:
    """Every ``/internal/v1`` route requires the token derived from ``internal_secret``."""

    def _client(self, test_settings: Settings) -> TestClient:
        app = FastAPI()
        app.state.settings = test_settings
        guarded = APIRouter(prefix="/internal/v1", dependencies=[Depends(internal.require_internal_token)])

        @guarded.get("/probe")
        async def probe() -> dict[str, str]:
            return {"status": "ok"}

        app.include_router(guarded)
        return TestClient(app)

    def test_the_router_is_guarded(self) -> None:
        assert internal.router.prefix == "/internal/v1"
        assert [dependency.dependency for dependency in internal.router.dependencies] == [
            internal.require_internal_token
        ]

    def test_only_the_derived_token_passes(self, test_settings: Settings) -> None:
        client = self._client(test_settings)
        token = internal_token(test_settings.internal_secret)

        assert client.get("/internal/v1/probe", headers={"Authorization": f"Bearer {token}"}).json() == {"status": "ok"}
        assert client.get("/internal/v1/probe", headers={"Authorization": f"bearer {token}"}).status_code == 200
        for headers in (
            {},
            {"Authorization": "Bearer "},
            {"Authorization": f"Bearer {token[:-1]}"},
            {"Authorization": f"Basic {token}"},
            {"Authorization": f"Bearer {internal_token('another-secret')}"},
            # The secret itself is not the token.
            {"Authorization": f"Bearer {test_settings.internal_secret}"},
        ):
            response = client.get("/internal/v1/probe", headers=headers)
            assert response.status_code == 401, headers
            assert response.headers["www-authenticate"] == "Bearer"


class TestWebUi:
    """The web UI's files are served from its build directory and from nowhere else."""

    @pytest.fixture
    def dist(self, tmp_path: Path) -> Path:
        dist = tmp_path / "web" / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("<html>app</html>")
        (dist / "robots.txt").write_text("User-agent: *")
        (dist / "assets" / "app.js").write_text("console.log(1)")
        (tmp_path / "web" / "secret.txt").write_text("outside the build")
        (tmp_path / "ca.key").write_text("the CA key")
        (dist / "linked.txt").symlink_to(tmp_path / "ca.key")
        return dist

    def test_files_and_routes(self, test_settings: Settings, dist: Path) -> None:
        client = TestClient(create_app(test_settings.model_copy(update={"role": Role.API}), web_dist=dist))

        assert client.get("/robots.txt").text == "User-agent: *"
        assert client.get("/assets/app.js").text == "console.log(1)"
        # Every other path is a route of the single-page app.
        assert client.get("/projects/abc/overview").text == "<html>app</html>"
        assert client.get("/").text == "<html>app</html>"

    def test_the_page_is_checked_on_every_load_and_assets_are_kept(self, test_settings: Settings, dist: Path) -> None:
        """A release changes the page and the asset names it lists, never an asset under its old name."""
        client = TestClient(create_app(test_settings.model_copy(update={"role": Role.API}), web_dist=dist))

        for path in ("/", "/index.html", "/projects/abc/overview"):
            assert client.get(path).headers["cache-control"] == "no-cache"
        assert client.get("/assets/app.js").headers["cache-control"] == "public, max-age=31536000, immutable"
        assert "cache-control" not in client.get("/robots.txt").headers

    def test_every_response_names_the_release(self, test_settings: Settings, dist: Path) -> None:
        app = create_app(test_settings.model_copy(update={"role": Role.API}), web_dist=dist)

        @app.post("/boom")
        async def boom() -> None:
            raise RuntimeError("boom")

        client = TestClient(app, raise_server_exceptions=False)

        for path in ("/", "/assets/app.js", "/api/v1/projects"):
            assert client.get(path).headers["x-octoprox-version"] == __version__
        # The 500 for an unhandled error as well.
        assert client.post("/boom").headers["x-octoprox-version"] == __version__

    @pytest.mark.parametrize(
        "path",
        ["/%2e%2e/secret.txt", "/..%2fsecret.txt", "/%2e%2e%2fsecret.txt", "/%2e%2e/%2e%2e/ca.key", "/linked.txt"],
    )
    def test_nothing_outside_the_build_is_served(self, test_settings: Settings, dist: Path, path: str) -> None:
        """A percent-encoded ``..`` reaches the route decoded and unnormalised; a symlink can point anywhere."""
        client = TestClient(create_app(test_settings.model_copy(update={"role": Role.API}), web_dist=dist))

        response = client.get(path)

        assert response.status_code == 404
        assert "outside the build" not in response.text and "the CA key" not in response.text

    @pytest.mark.parametrize("built", [True, False])
    def test_mcp_and_the_paths_around_it_are_not_the_web_ui_s(
        self, build_app: Callable[..., FastAPI], dist: Path, tmp_path: Path, built: bool
    ) -> None:
        """Exact routes before the catch-all: POST reaches /mcp's auth chain, every other method is refused at once."""
        with TestClient(build_app(Role.API, web_dist=dist if built else tmp_path / "missing")) as client:
            posted = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert (posted.status_code, posted.json()["detail"]) == (401, "Authentication required")
            for method in ("GET", "DELETE"):
                refused = client.request(method, "/mcp")
                assert (refused.status_code, refused.headers["allow"], refused.json()) == (
                    405, "POST", {"detail": "Method Not Allowed"}
                ), method
            for method in ("GET", "POST"):
                well_known = client.request(method, "/.well-known/oauth-authorization-server")
                assert (well_known.status_code, well_known.json()) == (404, {"detail": "Not Found"}), method
            for path in ("/oauth/authorize", "/oauth/token", "/oauth/register", "/oauth/revoke"):
                for method in ("GET", "POST"):
                    signed_in = client.request(method, path)
                    assert (signed_in.status_code, signed_in.json()) == (
                        404, {"detail": "App sign-in is off on this install"}
                    ), (method, path)
            # The consent page of app sign-in is the web UI's, as is every other page; without a build, nothing is.
            for page in ("/oauth/consent", "/projects/x"):
                answer = client.get(page)
                assert answer.text == "<html>app</html>" if built else answer.status_code == 404, page

    def test_with_app_sign_in_on_its_paths_are_its_own(self, build_app: Callable[..., FastAPI], dist: Path) -> None:
        with TestClient(build_app(Role.API, web_dist=dist, public_url="http://localhost")) as client:
            metadata = client.get("/.well-known/oauth-authorization-server")
            other = client.get("/.well-known/openid-configuration")
            authorize = client.get("/oauth/authorize", follow_redirects=False)
            token = client.post("/oauth/token")
            fetched = [client.get(path) for path in ("/oauth/token", "/oauth/register", "/oauth/revoke")]
            consent = client.get("/oauth/consent")

        assert (metadata.status_code, metadata.json()["issuer"]) == (200, "http://localhost")
        assert (other.status_code, other.json()) == (404, {"detail": "Not Found"})
        # A bad authorize lands on the consent page's error view; the page itself is the web UI's.
        assert authorize.status_code == 303
        assert authorize.headers["location"].startswith("http://localhost/oauth/consent?error=invalid_request")
        assert (token.status_code, token.json()["error"]) == (401, "invalid_client")
        # A GET of a POST endpoint is JSON too, never the web page.
        assert [(f.status_code, f.headers["allow"], f.json()) for f in fetched] == [
            (405, "POST", {"detail": "Method Not Allowed"})
        ] * 3
        assert consent.text == "<html>app</html>"

    @pytest.mark.parametrize("page", ["/oauth/consent?request=x", "/OAuth/Consent/", "/oauth//consent"])
    def test_the_consent_page_is_never_shown_in_a_frame(self, test_settings: Settings, dist: Path, page: str) -> None:
        client = TestClient(create_app(test_settings.model_copy(update={"role": Role.API}), web_dist=dist))

        response = client.get(page)

        assert response.text == "<html>app</html>"
        assert (response.headers["x-frame-options"], response.headers["content-security-policy"]) == (
            "DENY", "frame-ancestors 'none'"
        )
        assert "x-frame-options" not in client.get("/projects/x").headers

    def test_with_mcp_off_its_paths_still_answer_json(self, test_settings: Settings, dist: Path) -> None:
        settings = test_settings.model_copy(update={"role": Role.API, "mcp_enabled": False})
        client = TestClient(create_app(settings, web_dist=dist))

        answers = {
            "/mcp": "MCP is turned off on this install",
            "/.well-known/oauth-protected-resource/mcp": "Not Found",
            "/oauth/authorize": "App sign-in is off on this install",
        }
        for path, detail in answers.items():
            for method in ("GET", "POST"):
                response = client.request(method, path)
                assert (response.status_code, response.json()) == (404, {"detail": detail}), (method, path)
        assert client.get("/projects/x").text == "<html>app</html>"

    def test_no_build_no_web_ui(self, test_settings: Settings, tmp_path: Path) -> None:
        app = create_app(test_settings.model_copy(update={"role": Role.API}), web_dist=tmp_path / "missing")

        assert "/{full_path:path}" not in {context.path for context in iter_route_contexts(app.routes)}

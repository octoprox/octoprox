# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for the settings of the role split: where each is read from and what it defaults to.

Every test builds ``Settings`` from the environment and its own YAML file (or
none) only: the ``.env`` file is skipped and the variables under test are
cleared, so neither the repository's config/dev.yaml nor the shell leaks in.
"""

from __future__ import annotations

import re
import socket
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from api.core import config
from api.core.config import Settings
from api.core.roles import JobKind, Role

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "_yaml_config_path", None)
    for name in (
        "ROLE",
        "WORKER_JOBS",
        "DB_APPLICATION_NAME",
        "INSTANCE_ID",
        "INTERNAL_API_URL",
        "REDIS_REQUEST_TIMEOUT",
        "FEED_COMPILE_INTERVAL",
        "RECONCILE_INTERVAL",
        "HEALTH_CHECK_CONCURRENCY",
        "DEFAULT_STRATEGY",
        "GEO_ECHO_ENABLED",
        "GEO_ECHO_HTTP3_PORT",
        "GEO_ECHO_HTTP3_CERT_PATH",
        "GEO_ECHO_HTTP3_KEY_PATH",
        "GEO_ECHO_HTTP3_ADVERTISE",
        "GEO_ECHO_HTTP3_MAX_AGE",
        "UDP_RELAY_ENABLED",
        "UDP_RELAY_ADVERTISE_HOST",
        "UDP_RELAY_PORT_RANGE",
        "UDP_RELAY_MAX_SOCKETS",
    ):
        monkeypatch.delenv(f"OCTOPROX_{name}", raising=False)


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


def _yaml(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str) -> None:
    path = tmp_path / "octoprox.yaml"
    path.write_text(text)
    monkeypatch.setattr(config, "_yaml_config_path", path)


class TestRole:
    def test_a_process_runs_everything_unless_told_otherwise(self) -> None:
        assert _settings().role is Role.ALL

    def test_is_read_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OCTOPROX_ROLE", "gateway")
        assert _settings().role is Role.GATEWAY

    def test_the_names_reserved_before_the_split_are_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OCTOPROX_ROLE", "data")
        with pytest.raises(ValidationError):
            _settings()


class TestWorkerJobs:
    def test_a_worker_runs_every_kind_by_default(self) -> None:
        assert _settings().worker_jobs == list(JobKind)

    def test_the_environment_lists_them_comma_separated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Not JSON, which is what pydantic-settings expects of a list variable unless told otherwise."""
        monkeypatch.setenv("OCTOPROX_WORKER_JOBS", "health,sync")
        assert _settings().worker_jobs == [JobKind.HEALTH, JobKind.SYNC]

    def test_spaces_empty_entries_and_repeats_are_forgiven(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OCTOPROX_WORKER_JOBS", " scale , ,health,scale")
        assert _settings().worker_jobs == [JobKind.SCALE, JobKind.HEALTH]

    def test_an_empty_list_runs_no_job_kinds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OCTOPROX_WORKER_JOBS", "")
        assert _settings().worker_jobs == []

    def test_an_unknown_kind_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OCTOPROX_WORKER_JOBS", "health,reboot")
        with pytest.raises(ValidationError, match="reboot"):
            _settings()

    def test_yaml_and_arguments_give_a_list(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _yaml(monkeypatch, tmp_path, "server:\n  worker_jobs: [enrich, reattribute]\n")
        assert _settings().worker_jobs == [JobKind.ENRICH, JobKind.REATTRIBUTE]
        assert _settings(worker_jobs=["provision"]).worker_jobs == [JobKind.PROVISION]


class TestDatabaseApplicationName:
    def test_unset_it_names_the_role(self) -> None:
        """So pg_stat_activity tells the roles' load apart."""
        settings = _settings(role=Role.WORKER)

        assert settings.db_application_name == "octoprox-worker"
        assert settings.database_url_sync.endswith("?application_name=octoprox-worker")

    def test_a_name_given_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert (
            _settings(role=Role.WORKER, db_application_name="reporting").db_application_name
            == "reporting"
        )
        monkeypatch.setenv("OCTOPROX_DB_APPLICATION_NAME", "octoprox-blue")
        assert _settings(role=Role.API).db_application_name == "octoprox-blue"


class TestInstanceId:
    def test_unset_it_names_the_host_with_a_suffix_per_process(self) -> None:
        first, second = _settings().instance_id, _settings().instance_id

        for instance_id in (first, second):
            assert re.fullmatch(re.escape(socket.gethostname()) + r"-[0-9a-f]{6}", instance_id)
        assert first != second

    def test_a_given_id_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OCTOPROX_INSTANCE_ID", "octoprox-gateway-1")
        assert _settings().instance_id == "octoprox-gateway-1"


class TestInternalApiUrl:
    def test_a_trailing_slash_is_dropped(self) -> None:
        """Gateways append paths to it."""
        assert (
            _settings(internal_api_url=" http://octoprox-api:8000/ ").internal_api_url
            == "http://octoprox-api:8000"
        )

    def test_it_must_be_an_http_url(self) -> None:
        with pytest.raises(ValidationError, match="internal_api_url"):
            _settings(internal_api_url="octoprox-api:8000")


class TestRedisRequestTimeout:
    def test_is_read_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OCTOPROX_REDIS_REQUEST_TIMEOUT", "0.5")
        assert _settings().redis_request_timeout == 0.5

    def test_a_deadline_of_nothing_is_refused(self) -> None:
        """It bounds every call a request or a save waits on; zero would fail them all."""
        with pytest.raises(ValidationError, match="redis_request_timeout"):
            _settings(redis_request_timeout=0)


class TestReconcileInterval:
    def test_is_read_from_the_environment_without_the_feed_prefix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every role reads it, though its YAML key sits under ``feed:``."""
        monkeypatch.setenv("OCTOPROX_RECONCILE_INTERVAL", "600")
        assert _settings().reconcile_interval == 600

    def test_must_be_positive(self) -> None:
        with pytest.raises(ValidationError, match="reconcile_interval"):
            _settings(reconcile_interval=0)


class TestDefaultStrategy:
    def test_a_name_no_router_has_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """So every role stops at start, as 5.0.11 did, rather than a gateway failing each request it routes by it."""
        monkeypatch.setenv("OCTOPROX_DEFAULT_STRATEGY", "fastest")
        with pytest.raises(ValidationError, match="Unknown strategy: fastest"):
            _settings()

    def test_a_known_name_is_kept_as_routers_know_it(self) -> None:
        assert _settings(default_strategy="Health_Based").default_strategy == "health_based"


class TestMcp:
    def test_on_at_sixty_requests_a_minute_unless_told_otherwise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OCTOPROX_MCP_ENABLED", raising=False)
        monkeypatch.delenv("OCTOPROX_MCP_REQUESTS_PER_MINUTE", raising=False)
        assert (_settings().mcp_enabled, _settings().mcp_requests_per_minute) == (True, 60)

    def test_a_limit_of_nothing_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="mcp_requests_per_minute"):
            _settings(mcp_requests_per_minute=0)

    def test_the_cors_origins_and_the_public_url_s_may_call_it(self) -> None:
        settings = _settings(cors_origins=["http://localhost:5173/", "HTTPS://Tools.Example"], public_url="https://proxy.example.com/")
        assert settings.mcp_origins == {"http://localhost:5173", "https://tools.example", "https://proxy.example.com"}

    def test_cors_open_to_any_origin_opens_it_too(self) -> None:
        assert _settings(cors_origins=["*"], public_url="https://proxy.example.com").mcp_origins is None

    @pytest.mark.parametrize(
        ("public_url", "url"),
        [("https://proxy.example.com/", "https://proxy.example.com/mcp"), ("http://10.0.0.5:8000", "http://10.0.0.5:8000/mcp"), ("", None)],
    )
    def test_assistants_connect_at_the_public_url(self, public_url: str, url: str | None) -> None:
        assert _settings(public_url=public_url).mcp_url == url

    @pytest.mark.parametrize(
        ("public_url", "issuer"),
        [("https://proxy.example.com/", "https://proxy.example.com"), ("http://localhost:8000", "http://localhost:8000"), ("", None)],
    )
    def test_apps_sign_in_with_the_public_url_as_issuer(self, public_url: str, issuer: str | None) -> None:
        assert _settings(public_url=public_url).mcp_issuer == issuer

    @pytest.mark.parametrize(
        ("overrides", "on"),
        [
            ({"public_url": "https://proxy.example.com"}, True),
            ({"public_url": "http://localhost:8000"}, True),
            ({"public_url": "http://127.0.0.1:8000"}, True),
            ({"public_url": "http://[::1]:8000"}, True),
            # OAuth needs https away from the person's own machine.
            ({"public_url": "http://proxy.example.com"}, False),
            ({"public_url": "http://10.0.0.5:8000"}, False),
            ({"public_url": ""}, False),
            ({"public_url": "https://proxy.example.com", "mcp_oauth_enabled": False}, False),
            ({"public_url": "https://proxy.example.com", "mcp_enabled": False}, False),
        ],
    )
    def test_apps_sign_in_with_mcp_and_app_sign_in_on_at_an_https_or_loopback_url(
        self, overrides: dict[str, Any], on: bool
    ) -> None:
        assert _settings(**overrides).mcp_app_sign_in is on

    def test_app_sign_in_is_on_unless_told_otherwise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OCTOPROX_MCP_OAUTH_ENABLED", raising=False)
        assert _settings().mcp_oauth_enabled is True


class TestEchoHttp3:
    def test_off_unless_a_port_a_certificate_and_a_key_are_set(self) -> None:
        settings = _settings()
        assert (settings.geo_echo_http3_port, settings.geo_echo_http3_max_age) == (0, 3600)
        assert not settings.geo_echo_http3_on

        files = {"geo_echo_http3_cert_path": "/tls/tls.crt", "geo_echo_http3_key_path": "/tls/tls.key"}
        assert _settings(geo_echo_http3_port=8443, **files).geo_echo_http3_on
        assert not _settings(**files).geo_echo_http3_on
        assert not _settings(geo_echo_http3_port=8443, geo_echo_http3_cert_path="/tls/tls.crt").geo_echo_http3_on
        # Nor while /echo itself is off.
        assert not _settings(geo_echo_enabled=False, geo_echo_http3_port=8443, **files).geo_echo_http3_on

    def test_is_read_from_the_yaml_echo_section(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _yaml(
            monkeypatch,
            tmp_path,
            "geo:\n"
            "  echo:\n"
            "    trusted_proxies: [10.0.0.0/8]\n"
            "    http3:\n"
            "      port: 8443\n"
            "      cert_path: /tls/tls.crt\n"
            "      key_path: /tls/tls.key\n"
            "      advertise: echo.example.com:443\n"
            "      max_age_seconds: 300\n",
        )
        settings = _settings()

        assert settings.geo_echo_trusted_proxies == ["10.0.0.0/8"]
        assert (settings.geo_echo_http3_port, settings.geo_echo_http3_cert_path, settings.geo_echo_http3_key_path) == (
            8443,
            "/tls/tls.crt",
            "/tls/tls.key",
        )
        assert settings.geo_echo_http3_alt_svc == 'h3="echo.example.com:443"; ma=300'

    def test_is_read_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name, value in {
            "PORT": "8443",
            "CERT_PATH": "/tls/tls.crt",
            "KEY_PATH": "/tls/tls.key",
            "ADVERTISE": ":443",
            "MAX_AGE": "60",
        }.items():
            monkeypatch.setenv(f"OCTOPROX_GEO_ECHO_HTTP3_{name}", value)
        settings = _settings()

        assert settings.geo_echo_http3_on
        assert settings.geo_echo_http3_alt_svc == 'h3=":443"; ma=60'

    def test_advertises_its_own_port_on_the_same_host_by_default(self) -> None:
        assert _settings(geo_echo_http3_port=8443).geo_echo_http3_alt_svc == 'h3=":8443"; ma=3600'

    @pytest.mark.parametrize(
        ("advertise", "kept"),
        [(" :8443 ", ":8443"), ("echo.example.com:8443", "echo.example.com:8443"), ("[2001:db8::1]:443", "[2001:db8::1]:443")],
    )
    def test_an_authority_is_a_host_and_a_port(self, advertise: str, kept: str) -> None:
        assert _settings(geo_echo_http3_advertise=advertise).geo_echo_http3_advertise == kept

    @pytest.mark.parametrize(
        "advertise",
        [
            "8443", "echo.example.com", ":0", ":70000", 'x":443', ":443; ma=1", "echo.example.com:443\r\nX: y",
            ".echo.example.com:8443", "echo..example.com:8443", f"{'x' * 64}.example.com:8443",
        ],
    )
    def test_anything_else_is_refused(self, advertise: str) -> None:
        """It is written between quotes into every /echo answer's Alt-Svc header, and its host into the SOCKS5 header
        of every check through a vendor's relay."""
        with pytest.raises(ValidationError, match="geo_echo_http3_advertise"):
            _settings(geo_echo_http3_advertise=advertise)

    @pytest.mark.parametrize("overrides", [{"geo_echo_http3_port": 70000}, {"geo_echo_http3_max_age": 0}])
    def test_a_port_out_of_range_or_a_max_age_of_nothing_is_refused(self, overrides: dict[str, int]) -> None:
        with pytest.raises(ValidationError):
            _settings(**overrides)


class TestUdpRelay:
    def test_is_off_by_default_and_once_on_uses_ports_the_kernel_picks_and_names_the_local_address(self) -> None:
        """Off, so each deployment whose clients reach its gateways directly over UDP turns it on."""
        settings = _settings()
        assert settings.udp_relay_enabled is False
        assert (settings.udp_relay_advertise_host, settings.udp_relay_port_range) == ("", "")
        assert settings.udp_relay_ports is None
        assert settings.udp_relay_max_sockets == 12_000

    def test_is_read_from_the_yaml_proxy_section(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _yaml(
            monkeypatch,
            tmp_path,
            "proxy:\n"
            "  udp_relay:\n"
            "    enabled: true\n"
            "    advertise_host: 203.0.113.10\n"
            "    port_range: 40000-40099\n"
            "    max_sockets: 5000\n",
        )
        settings = _settings()

        assert settings.udp_relay_enabled is True
        assert settings.udp_relay_advertise_host == "203.0.113.10"
        assert settings.udp_relay_ports == (40000, 40099)
        assert settings.udp_relay_max_sockets == 5000

    def test_is_read_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OCTOPROX_UDP_RELAY_ENABLED", "true")
        monkeypatch.setenv("OCTOPROX_UDP_RELAY_ADVERTISE_HOST", " 203.0.113.10 ")
        monkeypatch.setenv("OCTOPROX_UDP_RELAY_PORT_RANGE", "40000-40000")
        monkeypatch.setenv("OCTOPROX_UDP_RELAY_MAX_SOCKETS", "20000")
        settings = _settings()

        assert settings.udp_relay_enabled is True
        assert settings.udp_relay_advertise_host == "203.0.113.10"
        assert settings.udp_relay_ports == (40000, 40000)
        assert settings.udp_relay_max_sockets == 20_000

    def test_a_socket_cap_below_four_is_refused_naming_the_setting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An association may need four sockets to carry its first QUIC connection: a cap of three would admit none."""
        monkeypatch.setenv("OCTOPROX_UDP_RELAY_MAX_SOCKETS", "3")
        with pytest.raises(ValidationError, match="udp_relay_max_sockets\n  Input should be greater than or equal to 4"):
            _settings()

    @pytest.mark.parametrize("advertise", ["relay.example.com", "2001:db8::1", "203.0.113.300"])
    def test_an_advertise_host_other_than_an_ipv4_address_is_refused(self, advertise: str) -> None:
        """The reply names it as an IPv4 address, the only kind every client takes."""
        with pytest.raises(ValidationError, match="udp_relay_advertise_host"):
            _settings(udp_relay_advertise_host=advertise)

    @pytest.mark.parametrize("port_range", ["40000", "40099-40000", "0-10", "40000-70000", "40000:40099", "a-b"])
    def test_a_port_range_other_than_first_last_in_order_is_refused(self, port_range: str) -> None:
        with pytest.raises(ValidationError, match="udp_relay_port_range"):
            _settings(udp_relay_port_range=port_range)


class TestProxyProtocol:
    def test_is_off_by_default(self) -> None:
        assert _settings().proxy_protocol_enabled is False

    def test_is_read_from_the_yaml_proxy_section(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _yaml(monkeypatch, tmp_path, "proxy:\n  proxy_protocol:\n    enabled: true\n")
        assert _settings().proxy_protocol_enabled is True

    def test_is_read_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OCTOPROX_PROXY_PROTOCOL_ENABLED", "true")
        assert _settings().proxy_protocol_enabled is True


class TestRetiredSettings:
    def test_a_5x_file_that_sets_the_observation_flush_still_loads(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Workers ingest observations as they arrive, so 6.0 ignores the flush 5.x read and still reads its sibling."""
        _yaml(
            monkeypatch,
            tmp_path,
            "geo:\n"
            "  observations:\n"
            "    publish_interval_seconds: 2\n"
            "    flush_interval_seconds: 30\n",
        )

        assert _settings().geo_observation_publish_interval == 2


class TestYamlKeys:
    def test_the_new_settings_sit_beside_their_siblings(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _yaml(
            monkeypatch,
            tmp_path,
            "redis:\n"
            "  url: redis://redis:6379/0\n"
            "  request_timeout_seconds: 0.5\n"
            "feed:\n"
            "  compile_interval_seconds: 2\n"
            "  reconcile_interval_seconds: 120\n"
            "proxy:\n"
            "  health_check:\n"
            "    concurrency: 8\n",
        )
        settings = _settings()

        assert settings.redis_request_timeout == 0.5
        assert (settings.feed_compile_interval, settings.reconcile_interval) == (2, 120)
        assert settings.health_check_concurrency == 8

    def test_defaults_without_them(self) -> None:
        settings = _settings()

        assert settings.redis_request_timeout == 2.0
        # A compile at most once a second; everything read in full once an hour.
        assert (settings.feed_compile_interval, settings.reconcile_interval) == (1.0, 3600.0)
        assert settings.health_check_concurrency == 50
        assert settings.internal_api_url == "http://localhost:8000"

    @pytest.mark.parametrize("name", ["dev.yaml", "prod.yaml"])
    def test_the_shipped_files_load_and_leave_the_session_name_to_the_role(
        self, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        monkeypatch.setattr(config, "_yaml_config_path", CONFIG_DIR / name)
        settings = _settings(role=Role.CONTROLLER)

        assert settings.db_application_name == "octoprox-controller"
        assert settings.health_check_concurrency == 50
        # The files spell out the Redis deadline and the feed's intervals.
        shipped = config._load_yaml_config(CONFIG_DIR / name)
        assert shipped["redis_request_timeout"] == settings.redis_request_timeout == 2
        assert shipped["feed_compile_interval"] == settings.feed_compile_interval == 1
        assert shipped["reconcile_interval"] == settings.reconcile_interval == 3600

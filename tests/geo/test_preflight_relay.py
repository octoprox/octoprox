# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for a UDP association's location check over HTTP/3 through its vendor's relay: judged as a TCP echo is, cached
apart from it, and refused on any failure, with no retry and no session move."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from api.core.config import Settings
from api.core.failure_log import classify_upstream_error
from api.core.stats import FailureKind
from api.core.vendor_udp import VendorAssociation
from api.db.redis import GEO_PREFLIGHT_KEY, RedisClient
from api.geo.models import ContradictedAction, LocationRules, UnknownAction
from api.geo.observations import ObservationRecorder
from api.geo.preflight import PreflightChecker, PreflightVerdict, RelayEcho
from api.geo.service import GeoService
from api.geo.settings import GeoSettingsStore
from api.geo.store import GeoDatabaseStore
from api.geo.verifier import RELAY_ECHO_SECONDS, ExitVerifier, RelayEchoFailedError
from api.models.location import LocationTarget
from api.models.project import Project
from api.models.proxy import Proxy, ProxyStatus
from api.providers.sdk.sources import IpDiscoverer
from api.routing.router import Router
from tests.geo.doubles import Refusals, Retired, Sightings, logged_refusals
from tests.geo.test_readers import MAXMIND_RECORD, write_mmdb

GB_IP = "81.2.69.160"
US_IP = "203.0.113.9"  # not in the test database; the echo endpoint's country decides
GB = LocationTarget(country="GB")
AUTHORITY = ("echo.example", 8443)
# The association's vendor leg: only the relay client would look at it.
VENDOR = cast(VendorAssociation, object())
ALL_RULES = [LocationRules(c, u) for c in ContradictedAction for u in UnknownAction]
TRUSTING = LocationRules(ContradictedAction.VENDOR, UnknownAction.VENDOR)
VERIFYING = LocationRules(ContradictedAction.REFUSE, UnknownAction.VENDOR)

# What an echo answers: (ip, country), None for a 503, or the error it fails with.
Answer = tuple[str, str | None] | Exception | None


def _response(answer: Answer) -> httpx.Response:
    if isinstance(answer, Exception):
        raise answer
    if answer is None:
        return httpx.Response(503)
    ip, country = answer
    return httpx.Response(200, json={"ip": ip, "country": country})


class _Echoes:
    """The echo through the proxy (``tcp``) and over HTTP/3 through the vendor's relay (``relay``), counting each."""

    def __init__(self, tcp: Answer, relay: Answer) -> None:
        self.tcp = tcp
        self.relay = relay
        self.tcp_calls = 0
        self.relay_calls: list[tuple[Any, tuple[str, int], float]] = []

    def factory(self, proxy_url: str, timeout: float) -> httpx.AsyncClient:
        def answer(request: httpx.Request) -> httpx.Response:
            self.tcp_calls += 1
            return _response(self.tcp)

        return httpx.AsyncClient(transport=httpx.MockTransport(answer), timeout=timeout)

    async def get(
        self, vendor: Any, url: str, authority: tuple[str, int], timeout: float
    ) -> httpx.Response:
        self.relay_calls.append((vendor, authority, timeout))
        return _response(self.relay)


@pytest.fixture
async def geo_service(tmp_path: Path) -> GeoService:
    db = write_mmdb(tmp_path / "city.mmdb", "GeoLite2-City", {"81.2.69.0/24": MAXMIND_RECORD})
    store = GeoDatabaseStore(None, tmp_path / "cache", [{"path": str(db)}])
    await store.sync_all()
    settings = Settings(instance_id="t", geo_lookup_ip_path="ip", geo_lookup_country_path="country")  # type: ignore[call-arg]
    return GeoService(settings, store, GeoSettingsStore(settings, None), ObservationRecorder(None))


def _echoes(
    geo_service: GeoService, tcp: Answer = (GB_IP, "GB"), relay: Answer = (GB_IP, "GB")
) -> _Echoes:
    echoes = _Echoes(tcp, relay)
    geo_service.discoverer = lambda: IpDiscoverer(  # type: ignore[method-assign]
        geo_service.echo_spec(),
        client_factory=echoes.factory,
        relay_echo=lambda: echoes,  # type: ignore[arg-type, return-value]
    )
    return echoes


def _checker(geo_service: GeoService, redis_client: RedisClient | None = None) -> PreflightChecker:
    return PreflightChecker(geo_service, redis_client, sightings=Sightings(), exclusions=Retired())


def _project(
    rules: LocationRules = VERIFYING, *, preflight: bool = True, move: bool = False
) -> Project:
    return Project(
        id="proj",
        name="P",
        username="u",
        password="p",
        location_preflight=preflight,
        location_contradicted=rules.contradicted,
        location_unknown=rules.unknown,
        location_session_move=move,
    )


def _gateway(generation: int = 0) -> Proxy:
    """The dynamic gateway rendered for client session ``s`` at ``generation``."""
    metadata: dict[str, object] = {"dynamic_sessions": "true", "session_id": f"vendor-{generation}"}
    if generation:
        metadata["session_generation"] = generation
    return Proxy(
        id="gw",
        host="gw.example",
        port=8000,
        connector_id="conn",
        username="u",
        password="p",
        status=ProxyStatus.HEALTHY,
        metadata=metadata,
    )


SESSION_KEY = GEO_PREFLIGHT_KEY.format(project_id="proj", proxy_id="gw") + ":s:GB"


def _relay() -> RelayEcho:
    return RelayEcho(VENDOR, AUTHORITY)


class TestRelayEchoPath:
    @pytest.mark.parametrize("rules", ALL_RULES, ids=str)
    @pytest.mark.parametrize(
        "answer",
        [(GB_IP, "GB"), (US_IP, "US"), (US_IP, None), None],
        ids=["match", "mismatch", "unplaced", "failed"],
    )
    async def test_a_verdict_over_http3_is_judged_as_over_tcp(
        self, geo_service: GeoService, rules: LocationRules, answer: Answer
    ) -> None:
        _echoes(geo_service, tcp=answer, relay=answer)
        checker = _checker(geo_service)
        project = _project(rules)

        over_tcp = await checker.check(project, _gateway(), session_id="s", requested=GB)
        over_relay = await checker.check(
            project, _gateway(), session_id="s", requested=GB, path=_relay()
        )

        assert over_relay._replace(checked_at=None) == over_tcp._replace(checked_at=None)
        assert over_relay.acceptable(rules) == over_tcp.acceptable(rules)
        assert over_relay.echo_failed == (answer is None)

    async def test_the_echo_goes_to_the_relay_at_the_advertised_authority(
        self, geo_service: GeoService
    ) -> None:
        echoes = _echoes(geo_service)
        await _checker(geo_service).check(
            _project(), _gateway(), session_id="s", requested=GB, path=_relay(), timeout=2.5
        )
        assert echoes.relay_calls == [(VENDOR, AUTHORITY, 2.5)] and echoes.tcp_calls == 0

    async def test_its_verdict_is_cached_apart_from_the_sessions_tcp_verdict(
        self, geo_service: GeoService, redis_client: RedisClient
    ) -> None:
        echoes = _echoes(geo_service)
        checker = _checker(geo_service, redis_client)

        over_tcp = await checker.check(_project(), _gateway(), session_id="s", requested=GB)
        await checker.settle()
        # A fresh TCP verdict never stands in for the relay's.
        over_relay = await checker.check(
            _project(), _gateway(), session_id="s", requested=GB, path=_relay()
        )
        await checker.settle()

        assert len(echoes.relay_calls) == 1 and echoes.tcp_calls == 1
        assert await checker._cached(SESSION_KEY) == over_tcp._replace(cached=True)
        assert await checker._cached(SESSION_KEY + ":udp") == over_relay._replace(cached=True)
        # Another association of the session within the TTL reads it; the session's TCP requests read theirs.
        again = await checker.check(
            _project(), _gateway(), session_id="s", requested=GB, path=_relay()
        )
        assert again.cached and len(echoes.relay_calls) == 1 and checker.checks == 2
        assert (await checker.check(_project(), _gateway(), session_id="s", requested=GB)).cached

    async def test_a_relay_verdict_answers_only_the_vendor_session_it_was_echoed_through(
        self, geo_service: GeoService, redis_client: RedisClient
    ) -> None:
        """An association cannot follow a move: its vendor session is open. A TCP request still follows one."""
        echoes = _echoes(geo_service)
        checker = _checker(geo_service, redis_client)
        moved = PreflightVerdict(
            ok=True,
            expected=GB,
            observed=GB,
            ip=GB_IP,
            reason="match",
            required_by="request",
            generation=1,
        )
        await checker._store(SESSION_KEY, moved, ttl=600)
        await checker._store(SESSION_KEY + ":udp", moved, ttl=600)

        followed = await checker.check(_project(), _gateway(0), session_id="s", requested=GB)
        assert followed.generation == 1 and followed.cached and echoes.tcp_calls == 0

        echoed = await checker.check(
            _project(), _gateway(0), session_id="s", requested=GB, path=_relay()
        )
        assert echoed.generation == 0 and not echoed.cached and len(echoes.relay_calls) == 1

    async def test_generation_of_reads_the_sessions_tcp_verdict(
        self, geo_service: GeoService, redis_client: RedisClient
    ) -> None:
        checker = _checker(geo_service, redis_client)
        project = _project()
        assert await checker.generation_of(project, _gateway(), "s", GB) == 0

        moved = PreflightVerdict(
            ok=True,
            expected=GB,
            observed=GB,
            ip=GB_IP,
            reason="match",
            required_by="request",
            generation=2,
        )
        await checker._store(SESSION_KEY, moved, ttl=600)
        assert await checker.generation_of(project, _gateway(), "s", GB) == 2
        # Never back from where the row was rendered.
        assert await checker.generation_of(project, _gateway(3), "s", GB) == 3
        # A verdict of the relay's own, or for another requirement, says nothing about the session.
        await checker._store(SESSION_KEY, moved._replace(required_by="vendor"), ttl=600)
        await checker._store(SESSION_KEY + ":udp", moved, ttl=600)
        assert await checker.generation_of(project, _gateway(), "s", GB) == 0


def _router(row: Proxy | None = None) -> MagicMock:
    router = MagicMock(spec=Router)
    router.declared_countries = MagicMock(return_value=[])
    router.get_proxy = MagicMock(side_effect=lambda proxy_id: row or _gateway())
    router.select_proxy_for_project = AsyncMock(return_value=_gateway())
    router.render_session = MagicMock(
        side_effect=lambda proxy, project_id, session_id, location, generation: _gateway(generation)
    )
    return router


@pytest.fixture
def refusals() -> Any:
    with logged_refusals() as logged:
        yield logged


class TestVerifyRelay:
    async def test_an_exit_in_place_goes_through(self, geo_service: GeoService) -> None:
        echoes = _echoes(geo_service)
        router = _router()

        decision = await ExitVerifier(_checker(geo_service), router).verify_relay(
            _project(), _gateway(), VENDOR, AUTHORITY, session_id="s", location=GB
        )

        assert not decision.rejected and decision.upstream_error is None
        assert decision.exit_ip is not None and decision.exit_ip.ip == GB_IP
        assert echoes.relay_calls == [(VENDOR, AUTHORITY, RELAY_ECHO_SECONDS)]
        assert decision.relay_echoed

    async def test_a_cached_verdict_goes_through_without_an_echo_through_the_vendors_relay(
        self, geo_service: GeoService, redis_client: RedisClient
    ) -> None:
        echoes = _echoes(geo_service)
        checker = _checker(geo_service, redis_client)
        verifier = ExitVerifier(checker, _router())

        echoed = await verifier.verify_relay(
            _project(), _gateway(), VENDOR, AUTHORITY, session_id="s", location=GB
        )
        await checker.settle()
        cached = await verifier.verify_relay(
            _project(), _gateway(), VENDOR, AUTHORITY, session_id="s", location=GB
        )

        assert echoed.relay_echoed and not echoed.refuses
        assert not cached.relay_echoed and not cached.refuses
        assert cached.exit_ip is not None and len(echoes.relay_calls) == 1

    async def test_a_mismatch_refuses_with_no_retry_and_no_move(
        self, geo_service: GeoService, refusals: Refusals
    ) -> None:
        echoes = _echoes(geo_service, relay=(US_IP, "US"))
        router = _router()
        checker = _checker(geo_service)

        decision = await ExitVerifier(checker, router).verify_relay(
            _project(move=True), _gateway(), VENDOR, AUTHORITY, session_id="s", location=GB
        )

        assert (
            decision.rejected
            and decision.rejection is not None
            and "mismatch" in decision.rejection
        )
        assert decision.proxy.id == "gw" and decision.upstream_error is None
        router.select_proxy_for_project.assert_not_called()
        router.render_session.assert_not_called()
        assert len(echoes.relay_calls) == 1 and checker.checks == 1
        assert [event["proxy_id"] for event in refusals.events] == ["gw"]

    @pytest.mark.parametrize("rules", ALL_RULES, ids=str)
    async def test_an_echo_that_gives_no_exit_refuses_whatever_the_rules(
        self, geo_service: GeoService, rules: LocationRules
    ) -> None:
        """Over TCP a failed echo refuses only where an answer could have; over the relay it says UDP is not carried."""
        _echoes(geo_service, tcp=None, relay=None)
        verifier = ExitVerifier(_checker(geo_service), _router())

        decision = await verifier.verify_relay(
            _project(rules), _gateway(), VENDOR, AUTHORITY, session_id="s", location=GB
        )

        assert isinstance(decision.upstream_error, RelayEchoFailedError)
        assert classify_upstream_error(decision.upstream_error, decision.proxy) == (
            FailureKind.UPSTREAM_ERROR,
            None,
        )
        if rules == TRUSTING:
            over_tcp = await verifier.verify(
                _project(rules),
                _gateway(),
                session_id="s",
                location=GB,
                target_host=None,
                attempts=1,
            )
            assert not over_tcp.rejected and over_tcp.upstream_error is None

    async def test_a_relay_that_stays_silent_is_a_timeout(self, geo_service: GeoService) -> None:
        silent = TimeoutError(
            "No answer from the HTTP/3 echo through the vendor's UDP relay within 4 seconds"
        )
        _echoes(geo_service, relay=silent)

        decision = await ExitVerifier(_checker(geo_service), _router()).verify_relay(
            _project(TRUSTING), _gateway(), VENDOR, AUTHORITY, session_id="s", location=GB
        )

        assert decision.upstream_error is silent
        assert classify_upstream_error(silent, decision.proxy) == (
            FailureKind.UPSTREAM_TIMEOUT,
            None,
        )

    async def test_a_check_that_errors_here_refuses_rather_than_letting_udp_through_unchecked(
        self, geo_service: GeoService
    ) -> None:
        """Any failure of an HTTP/3 check refuses (decision 4), not only the vendor's: a TCP check forwards instead."""
        unexpected = UnicodeError("label empty or too long")
        _echoes(geo_service, relay=unexpected)

        decision = await ExitVerifier(_checker(geo_service), _router()).verify_relay(
            _project(TRUSTING), _gateway(), VENDOR, AUTHORITY, session_id="s", location=GB
        )

        assert decision.refuses and decision.upstream_error is unexpected
        assert classify_upstream_error(unexpected, decision.proxy) == (
            FailureKind.UPSTREAM_ERROR,
            None,
        )

    async def test_a_failed_echo_is_cached_briefly_and_refuses_again(
        self, geo_service: GeoService, redis_client: RedisClient
    ) -> None:
        echoes = _echoes(geo_service, relay=None)
        checker = _checker(geo_service, redis_client)
        verifier = ExitVerifier(checker, _router())

        first = await verifier.verify_relay(
            _project(), _gateway(), VENDOR, AUTHORITY, session_id="s", location=GB
        )
        await checker.settle()
        second = await verifier.verify_relay(
            _project(), _gateway(), VENDOR, AUTHORITY, session_id="s", location=GB
        )

        assert isinstance(first.upstream_error, RelayEchoFailedError)
        assert isinstance(second.upstream_error, RelayEchoFailedError)
        assert len(echoes.relay_calls) == 1
        assert 0 < await redis_client.client.ttl(SESSION_KEY + ":udp") <= 30

    async def test_nothing_is_checked_where_preflight_does_not_apply(
        self, geo_service: GeoService
    ) -> None:
        echoes = _echoes(geo_service, relay=None)
        row = _gateway()

        decision = await ExitVerifier(_checker(geo_service), _router()).verify_relay(
            _project(preflight=False), row, VENDOR, AUTHORITY, session_id="s", location=GB
        )

        assert decision.proxy is row and not decision.rejected and decision.upstream_error is None
        assert echoes.relay_calls == []


class TestFollowSession:
    async def test_the_association_renders_where_the_sessions_tcp_verdict_moved_it(
        self, geo_service: GeoService, redis_client: RedisClient
    ) -> None:
        checker = _checker(geo_service, redis_client)
        router = _router()
        verifier = ExitVerifier(checker, router)
        row = _gateway()
        assert await verifier.follow_session(_project(), row, session_id="s", location=GB) is row

        moved = PreflightVerdict(
            ok=True,
            expected=GB,
            observed=GB,
            ip=GB_IP,
            reason="match",
            required_by="request",
            generation=2,
        )
        await checker._store(SESSION_KEY, moved, ttl=600)
        followed = await verifier.follow_session(_project(), row, session_id="s", location=GB)

        assert followed.session_generation == 2
        router.render_session.assert_called_once_with(row, "proj", "s", GB, 2)
        # A session-less association has no session to follow.
        assert await verifier.follow_session(_project(), row, session_id=None, location=GB) is row

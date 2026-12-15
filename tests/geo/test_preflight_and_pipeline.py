# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for the preflight check and its verdict cache."""

import asyncio
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from api.core import utc_now
from api.core.config import Settings
from api.core.http_tunnel import TunnelRefusedError
from api.db.redis import GEO_PREFLIGHT_KEY, RedisClient
from api.geo.models import (
    ContradictedAction,
    LocationRules,
    UnknownAction,
)
from api.geo.observations import ObservationRecorder
from api.geo.preflight import PreflightChecker, PreflightVerdict
from api.geo.service import GeoService
from api.geo.settings import GeoSettingsStore
from api.geo.store import GeoDatabaseStore
from api.models.location import LocationTarget
from api.models.project import Project
from api.models.proxy import Proxy
from api.providers.sdk.sources import IpDiscoverer
from tests.geo.doubles import Retired, Sightings
from tests.geo.test_readers import MAXMIND_RECORD, write_mmdb
from tests.waits import until

GB_IP = "81.2.69.160"


def _checker(
    geo_service: GeoService,
    payload: object,
    status: int = 200,
    calls: list[str] | None = None,
    sightings: Sightings | None = None,
    retired: Retired | None = None,
) -> PreflightChecker:
    """A checker whose echo requests answer ``payload`` without a network."""

    def factory(proxy_url: str, timeout: float) -> httpx.AsyncClient:
        if calls is not None:
            calls.append(proxy_url)
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(status, json=payload)), timeout=timeout
        )

    geo_service.discoverer = lambda: IpDiscoverer(geo_service.echo_spec(), client_factory=factory)  # type: ignore[method-assign]
    return PreflightChecker(geo_service, None, sightings=sightings or Sightings(), exclusions=retired or Retired())


@pytest.fixture
async def geo_service(tmp_path: Path) -> GeoService:
    db = write_mmdb(tmp_path / "city.mmdb", "GeoLite2-City", {"81.2.69.0/24": MAXMIND_RECORD})
    database_store = GeoDatabaseStore(None, tmp_path / "cache", [{"path": str(db)}])
    await database_store.sync_all()
    settings = Settings(instance_id="t", geo_lookup_ip_path="ip", geo_lookup_country_path="country")  # type: ignore[call-arg]
    return GeoService(settings, database_store, GeoSettingsStore(settings, None), ObservationRecorder(None))


# The four pairs of decisions the older tests were written against, by what they do at preflight.
TRUSTING = LocationRules(ContradictedAction.VENDOR, UnknownAction.VENDOR)  # never refuses
VERIFYING = LocationRules(ContradictedAction.REFUSE, UnknownAction.VENDOR)  # refuses contradictions
LOCATING = LocationRules(ContradictedAction.EVIDENCE, UnknownAction.REFUSE)  # refuses unknown exits
STRICT = LocationRules(ContradictedAction.REFUSE, UnknownAction.REFUSE)  # refuses both
ALL_RULES = [LocationRules(c, u) for c in ContradictedAction for u in UnknownAction]


def _project(rules: LocationRules = VERIFYING, preflight: bool = True) -> Project:
    return Project(
        id="proj", name="P", username="u", password="p", location_preflight=preflight,
        location_contradicted=rules.contradicted, location_unknown=rules.unknown,
    )


OFF = _project(preflight=False)
OBSERVE = _project(TRUSTING)
VERIFIED = _project(VERIFYING)
CONFIRMED = _project(STRICT)


def _proxy(**metadata: object) -> Proxy:
    return Proxy(host="gw", port=8000, connector_id="conn", username="u", password="p", metadata=dict(metadata))


@pytest.fixture
def sightings() -> Sightings:
    """The sightings preflight hands the gateway's sighting publisher for the workers' attribution, for pooled slots."""
    return Sightings()


class TestPreflight:
    def test_applies(self) -> None:
        slot = _proxy(session_id="slot-1")
        assert not PreflightChecker.applies(OFF, LocationTarget(country="GB"), slot)
        assert PreflightChecker.applies(OBSERVE, LocationTarget(country="GB"), slot)
        assert PreflightChecker.applies(CONFIRMED, LocationTarget(country="GB"), slot)
        assert not PreflightChecker.applies(VERIFIED, None, slot)
        # A client that named nothing has no expectation: a pooled slot's own promise is judged on the row, not here.
        assert not PreflightChecker.applies(VERIFIED, None, _proxy(session_id="s", geo="US"))
        assert not PreflightChecker.applies(VERIFIED, None, _proxy(session_id="s", vendor_country="US"))
        assert not PreflightChecker.applies(VERIFIED, None, _proxy(session_id="s", country="US", country_source="manual"))
        # A dynamic gateway always applies: the rendered place is the vendor's promise, and sampling decides the rest.
        assert PreflightChecker.applies(VERIFIED, None, _proxy(dynamic_sessions="true", geo="US"))
        # A fixed exit (no vendor session) is never checked: discovery placed
        # it and health checks re-read it, whatever was asked or promised.
        assert not PreflightChecker.applies(VERIFIED, LocationTarget(country="GB"), _proxy())
        assert not PreflightChecker.applies(VERIFIED, None, _proxy(geo="US"))
        assert not PreflightChecker.applies(VERIFIED, LocationTarget(country="GB"), _proxy(country="GB", country_source="manual"))

    def test_requirement(self) -> None:
        assert PreflightChecker.requirement(None, _proxy()) == (None, None)
        assert PreflightChecker.requirement(LocationTarget(country="GB"), _proxy()) == (LocationTarget(country="GB"), "request")
        assert PreflightChecker.requirement(None, _proxy(geo="US")) == (None, None)
        assert PreflightChecker.requirement(None, _proxy(dynamic_sessions="true", geo="US")) == (LocationTarget(country="US"), "vendor")
        requested = LocationTarget(country="US", state="NY", city="new_york")
        assert PreflightChecker.requirement(requested, _proxy()) == (requested, "request")
        # What a dynamic request rendered counts like the vendor's promise.
        rendered = _proxy(dynamic_sessions="true", geo="US", geo_state="CA", geo_city="los_angeles")
        assert PreflightChecker.requirement(None, rendered) == (LocationTarget(country="US", state="CA", city="los_angeles"), "vendor")
        # A client that named the country alone is not held to the state or city the slot was provisioned for.
        assert PreflightChecker.requirement(LocationTarget(country="US"), rendered) == (LocationTarget(country="US"), "request")
        # A state or city with no country to hang on is nothing to verify.
        assert PreflightChecker.requirement(None, _proxy(geo_state="CA")) == (None, None)
        # A pin is judged on the row, never at preflight.
        assert PreflightChecker.requirement(None, _proxy(session_id="s", country="GB", country_source="manual")) == (None, None)

    async def test_match(self, geo_service: GeoService, sightings: Sightings) -> None:
        calls: list[str] = []
        checker = _checker(geo_service, {"ip": GB_IP, "country": "GB"}, calls=calls, sightings=sightings)
        slot = _proxy()
        verdict = await checker.check(VERIFIED, slot, session_id="s", requested=LocationTarget(country="GB"))
        assert verdict.ok and verdict.observed == LocationTarget(country="GB") and verdict.expected == LocationTarget(country="GB") and verdict.reason == "match"
        # Echoed for this request, and when: what the exit headers tell a client.
        assert verdict.checked_at is not None and not verdict.cached
        assert calls == ["http://u:p@gw:8000"]
        assert checker.checks == 1 and checker.rejections == 0
        # The slot's sighting goes to a worker's attribution, which judges the slot's own claim and
        # records it: the gateway records nothing.
        assert geo_service.observation_recorder.pending == 0
        (sighting,) = sightings.messages
        # The databases' answer travels with the sighting, so the worker does not look the IP up again,
        # and so does when the exit was seen.
        assert [c.country for c in sighting.candidates] == ["GB"]
        assert sighting.observed_at is not None
        assert sighting.model_dump(exclude={"candidates", "observed_at"}) == {
            "proxy_id": slot.id, "ip": GB_IP, "source": "preflight",
            "endpoint_country": "GB", "endpoint_state": None, "endpoint_city": None, "session_id": "s",
        }

    async def test_a_slot_judged_out_is_retired_here_and_never_changed(self, geo_service: GeoService, sightings: Sightings) -> None:
        """Its own claim is judged on a copy: a refusing project's contradicted slot leaves this gateway's routing now."""
        retired = Retired()
        checker = _checker(geo_service, {"ip": GB_IP}, sightings=sightings, retired=retired)
        slot = _proxy(session_id="slot-1", geo="US")
        before = slot.model_copy(deep=True)
        verdict = await checker.check(VERIFIED, slot, session_id="s", requested=LocationTarget(country="GB"))
        assert verdict.ok  # the request's own place matched
        assert retired.ids == [slot.id] and slot == before and len(sightings.messages) == 1
        # A project that routes contradictions on the evidence keeps the slot.
        kept = _checker(geo_service, {"ip": GB_IP}, retired=(evidence := Retired()))
        await kept.check(_project(LOCATING), _proxy(session_id="slot-2", geo="US"), session_id="s", requested=LocationTarget(country="GB"))
        assert evidence.ids == []

    async def test_mismatch(self, geo_service: GeoService) -> None:
        checker = _checker(geo_service, {"ip": GB_IP, "country": "GB"})
        verdict = await checker.check(VERIFIED, _proxy(), session_id=None, requested=LocationTarget(country="US"))
        assert not verdict.ok and verdict.observed == LocationTarget(country="GB") and verdict.expected == LocationTarget(country="US")
        assert verdict.country_conflict is True and verdict.failed_levels == ("country",)
        assert verdict.endpoint_country == "GB" and checker.max_attempts == 3
        assert checker.rejections == 1
        assert "requested US" in PreflightChecker.rejection_message(verdict, VERIFYING)

    async def test_pooled_promise_is_judged_on_the_row_not_at_preflight(self, geo_service: GeoService, sightings: Sightings) -> None:
        checker = _checker(geo_service, {"ip": GB_IP}, sightings=sightings)
        verdict = await checker.check(OBSERVE, _proxy(session_id="s", geo="US"), session_id=None, requested=None)
        assert verdict.reason == "not applicable" and checker.checks == 0 and sightings.messages == []
        # A dynamic gateway's rendered country is the vendor's promise and is verified.
        rendered = _proxy(dynamic_sessions="true", session_id="abc", geo="US")
        verdict = await checker.check(OBSERVE, rendered, session_id="order-1", requested=None)
        assert not verdict.ok and verdict.expected == LocationTarget(country="US") and verdict.required_by == "vendor"

    async def test_untargeted_slot_with_observed_country_is_not_verified(self, geo_service: GeoService) -> None:
        checker = _checker(geo_service, {"ip": GB_IP})
        verdict = await checker.check(VERIFIED, _proxy(country="US", country_source="database"), session_id=None, requested=None)
        assert verdict.ok and verdict.reason == "not applicable" and checker.checks == 0

    async def test_unknown_location_is_ok(self, geo_service: GeoService) -> None:
        checker = _checker(geo_service, {"ip": "203.0.113.5"})
        verdict = await checker.check(VERIFIED, _proxy(), session_id=None, requested=LocationTarget(country="US"))
        assert verdict.ok and verdict.reason == "location unknown"
        # Open is a pass under verified and a refusal under confirmed, which wants the country placed.
        assert verdict.acceptable(TRUSTING) and verdict.acceptable(VERIFYING)
        assert not verdict.acceptable(LOCATING) and not verdict.acceptable(STRICT)
        assert PreflightChecker.rejection_message(verdict, STRICT) == "Exit country not confirmed: requested US, observed unknown (203.0.113.5)"

    async def test_echo_failure_refuses_where_an_answer_could(self, geo_service: GeoService, sightings: Sightings) -> None:
        checker = _checker(geo_service, {}, status=503, sightings=sightings)
        verdict = await checker.check(VERIFIED, _proxy(), session_id=None, requested=LocationTarget(country="US"))
        assert verdict.ok and verdict.reason == "echo request failed"
        assert geo_service.observation_recorder.pending == 0 and sightings.messages == []
        # Nothing was checked: the client's place is refused under every setting that could refuse an answer.
        assert verdict.acceptable(TRUSTING)
        assert not verdict.acceptable(VERIFYING) and not verdict.acceptable(LOCATING) and not verdict.acceptable(STRICT)
        assert PreflightChecker.rejection_message(verdict, STRICT) == "Exit location not checked, echo request failed: requested US"

    async def test_the_upstream_failing_the_echo_is_raised_and_not_cached(self, geo_service: GeoService) -> None:
        """It is the request's own failure: the next request through the same session asks the vendor again."""
        refusal = TunnelRefusedError(400, "Bad Request", "no upstream available")

        def factory(proxy_url: str, timeout: float) -> httpx.AsyncClient:
            def refuse(request: httpx.Request) -> httpx.Response:
                raise refusal

            return httpx.AsyncClient(transport=httpx.MockTransport(refuse), timeout=timeout)

        geo_service.discoverer = lambda: IpDiscoverer(geo_service.echo_spec(), client_factory=factory)  # type: ignore[method-assign]
        checker = PreflightChecker(geo_service, None, sightings=Sightings(), exclusions=Retired())
        stored: dict[str, str] = {}

        async def store(key: str, verdict: PreflightVerdict, ttl: int) -> None:
            stored[key] = verdict.to_json()

        checker._store = store  # type: ignore[method-assign]
        rendered = _proxy(dynamic_sessions="true", session_id="abc123", geo="GB")
        for _ in range(2):
            with pytest.raises(TunnelRefusedError):
                await checker.check(VERIFIED, rendered, session_id="order-1", requested=LocationTarget(country="GB"))
        assert stored == {} and checker.checks == 2

    def test_acceptable_per_level(self) -> None:
        expected = LocationTarget(country="US")
        contradicted = PreflightVerdict(ok=False, expected=expected, observed=LocationTarget(country="GB"), ip=GB_IP, reason="mismatch", country_conflict=True)
        # The client asked for US and the exit is in GB: only trusting the vendor's claim over the evidence forwards it.
        assert contradicted.acceptable(TRUSTING)
        assert not contradicted.acceptable(VERIFYING) and not contradicted.acceptable(LOCATING) and not contradicted.acceptable(STRICT)
        # A wrong city with the right country is a mismatch above observe.
        wrong_city = PreflightVerdict(ok=False, expected=LocationTarget(country="GB", city="manchester"), observed=LocationTarget(country="GB", city="london"), ip=GB_IP, reason="mismatch", country_conflict=False, city_conflict=True)
        assert wrong_city.acceptable(TRUSTING) and not wrong_city.acceptable(VERIFYING)
        # An open city under a confirmed country: the client asked for the city, so the levels that require placement refuse it.
        open_city = PreflightVerdict(ok=True, expected=LocationTarget(country="GB", city="manchester"), observed=LocationTarget(country="GB"), ip=GB_IP, reason="match", country_conflict=False, city_conflict=None, required_by="request")
        assert open_city.acceptable(TRUSTING) and open_city.acceptable(VERIFYING)
        assert not open_city.acceptable(LOCATING) and not open_city.acceptable(STRICT)
        assert open_city.open_levels == ("city",)
        # A sampled sighting with nothing required never refuses.
        sampled = PreflightVerdict(ok=True, expected=None, observed=LocationTarget(country="GB"), ip=GB_IP, reason="observed")
        assert all(sampled.acceptable(rules) for rules in ALL_RULES)

    async def test_no_expected_country_skips(self, geo_service: GeoService) -> None:
        checker = _checker(geo_service, {"ip": GB_IP})
        verdict = await checker.check(VERIFIED, _proxy(), session_id=None, requested=None)
        assert verdict.ok and verdict.reason == "not applicable" and checker.checks == 0

    def test_dynamic_rows_always_apply(self) -> None:
        gateway = _proxy(dynamic_sessions="true")
        assert PreflightChecker.applies(OBSERVE, None, gateway)
        assert not PreflightChecker.applies(OFF, LocationTarget(country="GB"), gateway)

    async def test_dynamic_session_is_verified_and_cached_per_client_session(self, geo_service: GeoService) -> None:
        checker = _checker(geo_service, {"ip": GB_IP, "country": "GB"})
        stored: dict[str, str] = {}

        async def store(key: str, verdict: PreflightVerdict, ttl: int) -> None:
            stored[key] = verdict.to_json()

        async def cached(key: str) -> PreflightVerdict | None:
            raw = stored.get(key)
            return PreflightVerdict.from_json(raw) if raw else None

        checker._store = store  # type: ignore[method-assign]
        checker._cached = cached  # type: ignore[method-assign]
        rendered = _proxy(dynamic_sessions="true", session_id="abc123", geo="GB")
        verdict = await checker.check(VERIFIED, rendered, session_id="order-1", requested=LocationTarget(country="GB"))
        assert verdict.ok and verdict.reason == "match" and checker.checks == 1
        # Written in the background: the request does not wait for it.
        assert stored == {}
        await checker.settle()
        # Keyed by the client session, which every generation of its vendor session shares.
        assert list(stored) == [GEO_PREFLIGHT_KEY.format(project_id="proj", proxy_id=rendered.id) + ":order-1:GB"]
        assert geo_service.observation_recorder._buffer[-1].session_id == "abc123"
        # Same vendor session again: served from the cache.
        again = await checker.check(VERIFIED, rendered, session_id="order-1", requested=LocationTarget(country="GB"))
        assert again.ok and checker.checks == 1
        # The same client session asking for another country is verified again, not served the GB verdict.
        moved = _proxy(dynamic_sessions="true", session_id="abc123", geo="US")
        moved.id = rendered.id
        mismatch = await checker.check(VERIFIED, moved, session_id="order-1", requested=LocationTarget(country="US"))
        assert not mismatch.ok and mismatch.expected == LocationTarget(country="US") and checker.checks == 2
        await checker.settle()
        assert GEO_PREFLIGHT_KEY.format(project_id="proj", proxy_id=rendered.id) + ":order-1:US" in stored
        # Another session on the same gateway row is its own verification.
        other = _proxy(dynamic_sessions="true", session_id="zzz999", geo="US")
        other.id = rendered.id
        mismatch = await checker.check(VERIFIED, other, session_id="order-2", requested=LocationTarget(country="US"))
        assert not mismatch.ok and checker.checks == 3

    async def test_dynamic_session_verdict_lives_no_longer_than_the_vendor_session(self, geo_service: GeoService) -> None:
        checker = _checker(geo_service, {"ip": GB_IP, "country": "GB"})
        ttls: list[int] = []

        async def store(key: str, verdict: PreflightVerdict, ttl: int) -> None:
            ttls.append(ttl)

        async def cached(key: str) -> PreflightVerdict | None:
            return None

        checker._store = store  # type: ignore[method-assign]
        checker._cached = cached  # type: ignore[method-assign]
        requested = LocationTarget(country="GB")
        for session_seconds in (180, 7200, None):
            rendered = _proxy(dynamic_sessions="true", session_id="abc123", geo="GB", session_seconds=session_seconds)
            await checker.check(VERIFIED, rendered, session_id="order-1", requested=requested)
        await checker.settle()
        # A 3-minute session, a 2-hour one (the preflight TTL is shorter), and one whose length the connector leaves to the vendor.
        assert ttls == [180, 600, 600]
        # The vendor's clock started with the echo, so a slow echo leaves the verdict that much less.
        rendered = _proxy(dynamic_sessions="true", session_id="abc123", geo="GB", session_seconds=180)
        assert checker._verdict_ttl(rendered, elapsed=4.2) == 176

    async def test_pooled_slot_verdict_is_reused_only_for_the_same_requirement(self, geo_service: GeoService) -> None:
        checker = _checker(geo_service, {"ip": GB_IP, "country": "GB"})
        stored: dict[str, str] = {}

        async def store(key: str, verdict: PreflightVerdict, ttl: int) -> None:
            stored[key] = verdict.to_json()

        async def cached(key: str) -> PreflightVerdict | None:
            raw = stored.get(key)
            return PreflightVerdict.from_json(raw) if raw else None

        checker._store = store  # type: ignore[method-assign]
        checker._cached = cached  # type: ignore[method-assign]
        slot = _proxy(session_id="slot-1", geo="US")
        # A client asked for US: one echo, cached under the slot's key and reused for the same ask.
        asked = await checker.check(VERIFIED, slot, session_id="order-1", requested=LocationTarget(country="US"))
        assert asked.required_by == "request" and not asked.ok and checker.checks == 1
        await checker.settle()
        assert list(stored) == [GEO_PREFLIGHT_KEY.format(project_id="proj", proxy_id=slot.id)]
        again = await checker.check(VERIFIED, slot, session_id="order-2", requested=LocationTarget(country="US"))
        assert again.expected == LocationTarget(country="US") and checker.checks == 1
        # A different ask through the same slot is judged afresh, not served the cached verdict for another place.
        other = await checker.check(VERIFIED, slot, session_id="order-3", requested=LocationTarget(country="GB"))
        assert other.expected == LocationTarget(country="GB") and other.ok and checker.checks == 2
        await checker.settle()
        assert (await checker.check(VERIFIED, slot, session_id="order-3", requested=LocationTarget(country="GB"))).ok
        assert checker.checks == 2

    async def test_rotating_request_is_sampled_and_uncached(self, geo_service: GeoService) -> None:
        checker = _checker(geo_service, {"ip": GB_IP, "country": "GB"})
        # No session_id: the request minted its own vendor session. The connector's sampling share rides along.
        skipped = await checker.check(
            VERIFIED, _proxy(dynamic_sessions="true", exit_sample_percent=0),
            session_id="1.2.3.4", requested=None,
        )
        assert skipped.reason == "not applicable" and checker.checks == 0
        rotating = _proxy(dynamic_sessions="true", exit_sample_percent=100)
        stored: list[str] = []

        async def store(key: str, verdict: PreflightVerdict, ttl: int) -> None:
            stored.append(key)

        checker._store = store  # type: ignore[method-assign]
        observed = await checker.check(VERIFIED, rotating, session_id="1.2.3.4", requested=None)
        assert observed.ok and observed.reason == "observed" and observed.observed == LocationTarget(country="GB") and checker.checks == 1
        assert stored == []  # nothing else will ever use this vendor session
        sighting = geo_service.observation_recorder._buffer[-1]
        assert sighting.claimed_country is None and sighting.resolved_country == "GB" and not sighting.country_conflict
        # A sampled rotating request that named a country is still judged.
        targeted = _proxy(dynamic_sessions="true", geo="US", exit_sample_percent=100)
        judged = await checker.check(VERIFIED, targeted, session_id=None, requested=LocationTarget(country="US"))
        assert not judged.ok and judged.reason == "mismatch" and checker.rejections == 1

    async def test_refusing_rules_verify_every_targeted_rotating_request(self, geo_service: GeoService) -> None:
        """Sampling thins observation; it never thins a guarantee."""
        checker = _checker(geo_service, {"ip": GB_IP, "country": "GB"})
        unsampled = _proxy(dynamic_sessions="true", exit_sample_percent=0)
        for project in (VERIFIED, CONFIRMED):
            verdict = await checker.check(project, unsampled, session_id=None, requested=LocationTarget(country="US"))
            assert not verdict.ok and verdict.reason == "mismatch"
        assert checker.checks == 2
        # A promised country (allow-list pick rendered into the request) counts as expected too.
        promised = _proxy(dynamic_sessions="true", geo="US", exit_sample_percent=0)
        assert not (await checker.check(VERIFIED, promised, session_id=None, requested=None)).ok
        # A vendor promise on a connector with no declared list cannot be refused under evidence + vendor:
        # the echo would change nothing, so the request is sampled; with a list it is verified every time.
        default = _project(LocationRules(ContradictedAction.EVIDENCE, UnknownAction.VENDOR))
        sampled = await checker.check(default, promised, session_id=None, requested=None)
        assert sampled.reason == "not applicable" and checker.checks == 3
        # With a list the exit is held to it best-effort under evidence: still sampled, so at 0% not checked.
        bounded = await checker.check(default, promised, session_id=None, requested=None, allowed=["US"])
        assert bounded.reason == "not applicable" and checker.checks == 3
        # On a sampled request the list applies and the refusal names it.
        always = _proxy(dynamic_sessions="true", geo="US", exit_sample_percent=100)
        checked = await checker.check(default, always, session_id=None, requested=None, allowed=["US"])
        assert not checked.ok and checker.checks == 4
        assert PreflightChecker.rejection_message(checked, default.location_rules, ["US"]).startswith("Exit country outside the connector's countries")
        # Rules that never refuse only record, so the percentage applies even when a country was asked.
        observed = await checker.check(OBSERVE, unsampled, session_id=None, requested=LocationTarget(country="US"))
        assert observed.reason == "not applicable" and checker.checks == 4

    async def test_state_and_city_are_verified_below_the_country(self, geo_service: GeoService) -> None:
        checker = _checker(geo_service, {"ip": GB_IP, "country": "GB"})
        target = LocationTarget(country="GB", state="ENG", city="london")
        ok = await checker.check(VERIFIED, _proxy(session_id="s1"), session_id="s", requested=target)
        assert ok.ok and ok.reason == "match" and ok.state_conflict is False and ok.city_conflict is False
        assert ok.expected == target and ok.observed == target
        # A wrong city is a mismatch even though the country is right; the country verdict stays clean.
        wrong = await checker.check(
            VERIFIED, _proxy(session_id="s2"), session_id=None,
            requested=LocationTarget(country="GB", city="manchester"),
        )
        assert not wrong.ok and wrong.reason == "mismatch" and wrong.city_conflict is True and wrong.state_conflict is None
        assert wrong.country_conflict is False and wrong.failed_levels == ("city",)
        assert wrong.observed == LocationTarget(country="GB", city="london")
        message = PreflightChecker.rejection_message(wrong, VERIFYING)
        assert message.startswith("Exit city mismatch: requested GB, city manchester, observed GB, city london")
        # What a dynamic request rendered is the claim when the request named nothing.
        rendered = _proxy(dynamic_sessions="true", session_id="abc", geo="GB", geo_state="SCT", geo_city="glasgow")
        judged = await checker.check(VERIFIED, rendered, session_id="order-1", requested=None)
        assert not judged.ok and judged.expected == LocationTarget(country="GB", state="SCT", city="glasgow")
        assert judged.state_conflict is True and judged.city_conflict is True
        # No database answer at a level is no verdict: the request goes through.
        unknown = _checker(geo_service, {"ip": "203.0.113.5"})
        verdict = await unknown.check(VERIFIED, _proxy(session_id="s3"), session_id=None, requested=LocationTarget(country="GB", state="SCT"))
        assert verdict.ok and verdict.reason == "location unknown" and verdict.state_conflict is None

    async def test_country_is_judged_under_the_project_conflict_rule(self, geo_service: GeoService) -> None:
        # The database says GB, the echo endpoint says FR: under consensus the independent sources
        # disagree, so a US claim is left unjudged and the request goes through, as attribution would.
        checker = _checker(geo_service, {"ip": GB_IP, "country": "FR"})
        verdict = await checker.check(VERIFIED, _proxy(session_id="s1"), session_id=None, requested=LocationTarget(country="US"))
        assert verdict.ok and verdict.country_conflict is None and verdict.reason == "match"
        # Under the first rule the top-ranked independent source decides.
        first = Project(id="proj", name="P", username="u", password="p", location_preflight=True, location_conflict_rule="first")
        verdict = await checker.check(first, _proxy(session_id="s2"), session_id=None, requested=LocationTarget(country="US"))
        assert not verdict.ok and verdict.country_conflict is True and verdict.observed == LocationTarget(country="GB")

    def test_verdict_roundtrip(self) -> None:
        verdict = PreflightVerdict(ok=False, expected=LocationTarget(country="US", state="NY"), observed=LocationTarget(country="GB", state="ENG"), ip=GB_IP, reason="mismatch", endpoint_country="GB", country_conflict=False, state_conflict=True, checked_at=datetime(2026, 10, 27, 9, 30, 5))
        parsed = PreflightVerdict.from_json(verdict.to_json())
        assert parsed == verdict
        moved = verdict._replace(generation=2, fresh_until=datetime(2026, 10, 27, 9, 40, 5))
        assert PreflightVerdict.from_json(moved.to_json()) == moved
        # Being read from the cache is not stored with the verdict.
        assert PreflightVerdict.from_json(verdict._replace(cached=True).to_json()) == verdict
        # A verdict cached before it carried its check time is still read, without one.
        assert PreflightVerdict.from_json('{"ok": true, "expected": null, "observed": null, "ip": "1.1.1.1", "reason": "observed"}') == PreflightVerdict(ok=True, expected=None, observed=None, ip="1.1.1.1", reason="observed")
        assert PreflightVerdict.from_json("garbage") is None
        # A verdict cached by the previous version, with bare country codes, is a miss.
        assert PreflightVerdict.from_json('{"ok": true, "expected": "GB", "observed": "GB", "ip": "1.1.1.1", "reason": "match"}') is None


class TestEchoTimeout:
    """A UDP association hands the check the setup budget left: the echo may take that long in all, then fails."""

    @staticmethod
    def _slow(geo_service: GeoService, seconds: float) -> None:
        async def answer(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(seconds)
            return httpx.Response(200, json={"ip": GB_IP, "country": "GB"})

        geo_service.discoverer = lambda: IpDiscoverer(  # type: ignore[method-assign]
            geo_service.echo_spec(),
            client_factory=lambda url, timeout: httpx.AsyncClient(transport=httpx.MockTransport(answer), timeout=timeout),
        )

    async def test_an_echo_past_the_timeout_fails_as_a_silent_upstream(self, geo_service: GeoService) -> None:
        checker = PreflightChecker(geo_service, None, sightings=Sightings(), exclusions=Retired())
        self._slow(geo_service, 5.0)
        loop = asyncio.get_running_loop()
        started = loop.time()
        # Worded with the echo's own bound, which the failure log keeps, not the proxy's connection timeout.
        with pytest.raises(TimeoutError, match=r"^No answer from the echo through the upstream proxy within 0\.05 seconds$"):
            await checker.check(
                VERIFIED, _proxy(session_id="slot-1"), session_id=None, requested=LocationTarget(country="GB"),
                timeout=0.05,
            )
        assert loop.time() - started < 1.0

    async def test_an_echo_within_the_timeout_is_judged_as_ever(self, geo_service: GeoService) -> None:
        checker = PreflightChecker(geo_service, None, sightings=Sightings(), exclusions=Retired())
        self._slow(geo_service, 0.01)
        verdict = await checker.check(
            VERIFIED, _proxy(session_id="slot-1"), session_id=None, requested=LocationTarget(country="GB"), timeout=2.0
        )
        assert verdict.ok and verdict.ip == GB_IP


class TestPreflightCache:
    async def test_a_verdict_is_written_without_holding_the_request(
        self, geo_service: GeoService, redis_client: RedisClient
    ) -> None:
        """The read before the echo is awaited; the write after it is not, and the gateway's stop settles it."""
        checker = _checker(geo_service, {"ip": GB_IP, "country": "GB"})
        checker._redis = redis_client
        released = asyncio.Event()
        store = checker._store

        async def held(key: str, verdict: PreflightVerdict, *, ttl: int) -> None:
            await released.wait()
            await store(key, verdict, ttl=ttl)

        checker._store = held  # type: ignore[method-assign]
        slot = _proxy(session_id="slot-1")
        key = GEO_PREFLIGHT_KEY.format(project_id="proj", proxy_id=slot.id)

        verdict = await asyncio.wait_for(checker.check(VERIFIED, slot, session_id=None, requested=LocationTarget(country="GB")), 1.0)

        assert verdict.ok and checker.checks == 1 and await checker._cached(key) is None
        settled = asyncio.create_task(checker.settle())
        await asyncio.sleep(0.05)
        assert not settled.done()
        released.set()
        await settled
        assert await checker._cached(key) == verdict._replace(cached=True)

    async def test_a_keys_verdicts_land_in_the_order_they_were_checked(self, redis_client: RedisClient) -> None:
        """Writes go out on several connections: a key's next verdict waits for the write before it, another key's not."""
        checker = PreflightChecker(MagicMock(spec=GeoService), redis_client, sightings=Sightings(), exclusions=Retired())
        released = asyncio.Event()
        landed: list[tuple[str, int]] = []
        store = checker._store

        async def held(key: str, verdict: PreflightVerdict, *, ttl: int) -> None:
            if key.endswith(":s:GB") and verdict.generation == 0:
                await released.wait()
            await store(key, verdict, ttl=ttl)
            landed.append((key[-4:], verdict.generation))

        checker._store = held  # type: ignore[method-assign]
        gb = LocationTarget(country="GB")
        refused = PreflightVerdict(ok=False, expected=gb, observed=LocationTarget(country="US"), ip="203.0.113.9", reason="mismatch")
        moved = PreflightVerdict(ok=True, expected=gb, observed=gb, ip=GB_IP, reason="match", generation=1)
        key = GEO_PREFLIGHT_KEY.format(project_id="p", proxy_id="gw") + ":s:GB"

        checker._store_later(key, refused, ttl=600, project_id="p")
        checker._store_later(key, moved, ttl=600, project_id="p")
        checker._store_later(key.replace(":s:", ":t:"), moved, ttl=600, project_id="p")
        await until(lambda: len(landed) == 1)
        await asyncio.sleep(0.05)
        assert landed == [("t:GB", 1)]
        released.set()
        await checker.settle()

        assert landed == [("t:GB", 1), ("s:GB", 0), ("s:GB", 1)]
        cached = await checker._cached(key)
        assert cached is not None and cached.generation == 1

    async def test_a_drop_waits_for_the_write_under_way_of_its_verdict(
        self, geo_service: GeoService, redis_client: RedisClient
    ) -> None:
        """What the verifier does right after a check whose slot left the pool: the verdict written meanwhile stays dropped."""
        checker = _checker(geo_service, {"ip": GB_IP, "country": "GB"})
        checker._redis = redis_client
        released = asyncio.Event()
        store = checker._store

        async def held(key: str, verdict: PreflightVerdict, *, ttl: int) -> None:
            await released.wait()
            await store(key, verdict, ttl=ttl)

        checker._store = held  # type: ignore[method-assign]
        slot = _proxy(session_id="slot-1")
        await checker.check(VERIFIED, slot, session_id=None, requested=LocationTarget(country="GB"))

        dropping = asyncio.create_task(checker.invalidate("proj", slot.id))
        await asyncio.sleep(0.05)
        assert not dropping.done()
        released.set()
        await dropping
        await checker.settle()
        assert await checker._cached(GEO_PREFLIGHT_KEY.format(project_id="proj", proxy_id=slot.id)) is None
        assert checker._writing == {}

    async def test_invalidate_drops_only_that_proxys_verdict(self, redis_client: RedisClient) -> None:
        """What the verifier does for a slot replaced while checked; a worker drops the same key when an exit moves."""
        checker = PreflightChecker(MagicMock(spec=GeoService), redis_client, sightings=Sightings(), exclusions=Retired())
        verdict = PreflightVerdict(ok=True, expected=LocationTarget(country="GB"), observed=LocationTarget(country="GB"), ip="81.2.69.160", reason="match")
        key = GEO_PREFLIGHT_KEY.format(project_id="p", proxy_id="x")
        other = GEO_PREFLIGHT_KEY.format(project_id="p", proxy_id="other")
        await checker._store(key, verdict, ttl=600)
        await checker._store(other, verdict, ttl=600)
        assert await checker._cached(key) == verdict._replace(cached=True)
        await checker.invalidate("p", "x")
        assert await checker._cached(key) is None and await checker._cached(other) == verdict._replace(cached=True)

    async def test_a_moved_sessions_key_outlives_its_verdict(self, redis_client: RedisClient) -> None:
        """A moved session keeps its generation past its verdict; any other verdict lives as its key, as before."""
        checker = PreflightChecker(MagicMock(spec=GeoService), redis_client, sightings=Sightings(), exclusions=Retired())
        gb = LocationTarget(country="GB")
        refused = PreflightVerdict(ok=False, expected=gb, observed=LocationTarget(country="US"), ip="203.0.113.9", reason="mismatch")
        moved = PreflightVerdict(ok=True, expected=gb, observed=gb, ip=GB_IP, reason="match", generation=1)
        key = GEO_PREFLIGHT_KEY.format(project_id="p", proxy_id="gw") + ":s:GB"
        await checker._store(key, refused, ttl=600)
        held = await checker._cached(key)
        assert held == refused._replace(cached=True) and await redis_client.client.ttl(key) <= 600
        await checker._store(key, moved, ttl=600)
        held = await checker._cached(key)
        assert held is not None and held.generation == 1 and held.ok and held.fresh_until is not None
        assert 600 < await redis_client.client.ttl(key) <= 900
        # A slower request's earlier generation simply replaces it: the next request moves the session again.
        await checker._store(key, refused, ttl=600)
        held = await checker._cached(key)
        assert held is not None and held.generation == 0

    async def test_a_session_moved_further_comes_back_for_the_caller_to_follow(
        self, geo_service: GeoService, redis_client: RedisClient
    ) -> None:
        """Preflight never renders: a later generation's verdict comes back as it is, and is echoed once asked there."""
        checker = _checker(geo_service, {"ip": GB_IP, "country": "GB"})
        checker._redis = redis_client
        gb = LocationTarget(country="GB")
        key = GEO_PREFLIGHT_KEY.format(project_id="proj", proxy_id="gw") + ":s:GB"
        stale = PreflightVerdict(
            ok=True, expected=gb, observed=gb, ip=GB_IP, reason="match", required_by="request", generation=2,
            fresh_until=datetime(2026, 1, 1),
        )
        await redis_client.client.set(key, stale.to_json(), ex=300)

        def gateway(generation: int) -> Proxy:
            proxy = _proxy(dynamic_sessions="true", session_id=f"vendor-{generation}")
            proxy.id = "gw"
            if generation:
                proxy.metadata["session_generation"] = generation
            return proxy

        # Rendered at generation 0, the session is told where it is, stale or not, without an echo.
        verdict = await checker.check(VERIFIED, gateway(0), session_id="s", requested=gb)
        assert verdict == stale._replace(cached=True) and checker.checks == 0
        # Rendered there, a stale verdict is echoed again on that generation, never on the one it left.
        verdict = await checker.check(VERIFIED, gateway(2), session_id="s", requested=gb)
        assert verdict.generation == 2 and not verdict.cached and checker.checks == 1
        assert geo_service.observation_recorder._buffer[-1].session_id == "vendor-2"
        await checker.settle()
        held = await checker._cached(key)
        assert held is not None and held.generation == 2 and held.is_fresh(utc_now())

    async def test_a_cache_without_redis_is_a_miss(self) -> None:
        checker = PreflightChecker(MagicMock(spec=GeoService), None, sightings=Sightings(), exclusions=Retired())
        await checker.invalidate("p", "x")
        assert await checker._cached(GEO_PREFLIGHT_KEY.format(project_id="p", proxy_id="x")) is None

    async def test_a_redis_that_does_not_answer_costs_each_cache_call_its_deadline(
        self, redis_client: RedisClient, test_redis_url: str
    ) -> None:
        """A request waits on the cache: a stuck Redis must cost it a miss, not the client's reply bound."""
        client = RedisClient(test_redis_url, request_timeout=0.2)
        await client.connect()
        checker = PreflightChecker(MagicMock(spec=GeoService), client, sightings=Sightings(), exclusions=Retired())
        gb = LocationTarget(country="GB")
        verdict = PreflightVerdict(ok=True, expected=gb, observed=gb, ip=GB_IP, reason="match")
        key = GEO_PREFLIGHT_KEY.format(project_id="p", proxy_id="x")
        try:
            await checker._store(key, verdict, ttl=600)
            await redis_client.client.client_pause(2000, all=True)
            loop = asyncio.get_running_loop()
            for call in (
                lambda: checker._cached(key),
                lambda: checker._store(key, verdict, ttl=600),
                lambda: checker.invalidate("p", "x"),
            ):
                started = loop.time()
                await call()
                assert loop.time() - started < 0.6
            assert await checker._cached(key) is None
        finally:
            await client.close()
        # Once Redis answers again the verdict cached before is there: the drop cut short never ran.
        await redis_client.client.ping()
        assert PreflightVerdict.from_json(await redis_client.client.get(key)) == verdict


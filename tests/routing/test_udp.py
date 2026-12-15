# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""UDP associations in routing: which connectors take UDP, and how a session's UDP and TCP share one vendor session.

Only connectors with HTTP/3 on, a proxy type of sessions whose provider declares a UDP relay and no domain whitelist
take UDP; a blacklist applies to each QUIC connection by name in the relay. A session the strategy holds
to a connector that takes no UDP is refused rather than moved, so its TCP keeps its exit; an unbound one is bound to a
UDP row, which its TCP then follows.
"""

from datetime import timedelta

import pytest
import structlog

from api.core import utc_now
from api.db.redis import RedisClient
from api.models.connector import Connector
from api.models.credential import Credential, CredentialType
from api.models.location import LocationTarget
from api.models.project import Project
from api.models.proxy import Proxy, ProxyProtocol
from api.providers.registry import build_registry
from api.routing.exclusions import LocalExclusions
from api.routing.router import Router, UdpEndpoint
from api.strategies.sticky import StickySessionStrategy
from tests.providers.udp import with_udp
from tests.routing.builder import FeedBuilder, default_registry, healthy
from tests.routing.test_country_routing import RecordingOnDemand

DE = LocationTarget(country="DE")
GB = LocationTarget(country="GB")
DYNAMIC = {"session_mode": "dynamic", "session_duration_minutes": 10}


def _oxylabs(
    connector_id: str, *, config: dict[str, object] = DYNAMIC, **fields: object
) -> Connector:
    return Connector(
        id=connector_id,
        name=connector_id,
        credential_id="cred-oxy",
        credential_type="oxylabs",
        project_id="p",
        config=dict(config),
        **fields,  # type: ignore[arg-type]
    )


def _gateway_row(proxy_id: str, connector_id: str) -> Proxy:
    """The one row of an Oxylabs dynamic-sessions connector, as the sync stores it."""
    return healthy(
        Proxy(
            id=proxy_id,
            host="pr.oxylabs.io",
            port=7777,
            protocol=ProxyProtocol.HTTP,
            username="customer-alice-sessid-probe0probe0-sesstime-10",
            password="{password}",
            connector_id=connector_id,
            metadata={
                "provider": "oxylabs",
                "proxy_type": "residential",
                "session_id": "probe0probe0",
                "dynamic_sessions": "true",
            },
        )
    )


def _feed(strategy: str = "round_robin", *, static_weight: int = 1, **udp: object) -> FeedBuilder:
    """Project ``p``: a static connector ``static`` (rows ``s1``, ``s2``, no UDP) and an Oxylabs dynamic connector ``udp``
    with HTTP/3 on (gateway row ``gw``), Oxylabs' session types declaring the relay ``udp`` (port 1080 unless given)."""
    return FeedBuilder(with_udp(build_registry(include_plugins=False), **udp)).add(
        Project(id="p", name="P", username="client", password="pw", routing_strategy=strategy),
        Credential(
            id="cred-static",
            name="Static",
            type=CredentialType.STATIC_PROXY_PROVIDER,
            project_id="p",
        ),
        Credential(
            id="cred-oxy",
            name="Oxylabs",
            type="oxylabs",
            project_id="p",
            config={"proxy_type": "residential", "username": "alice", "password": "s3cret"},
        ),
        Connector(
            id="static",
            name="Static",
            credential_id="cred-static",
            credential_type=CredentialType.STATIC_PROXY_PROVIDER,
            project_id="p",
            routing_config={"weight": static_weight},
        ),
        healthy(Proxy(id="s1", host="h1", port=1, connector_id="static")),
        healthy(Proxy(id="s2", host="h2", port=1, connector_id="static")),
        _oxylabs("udp", udp_enabled=True),
        _gateway_row("gw", "udp"),
    )


async def _ids(
    router: Router, picks: int, session_id: str | None = None, **options: object
) -> list[str]:
    """The rows ``picks`` selections in a row land on, "-" where nothing served."""
    selected = [
        await router.select_proxy_for_project("p", session_id, **options) for _ in range(picks)
    ]  # type: ignore[arg-type]
    return [proxy.id if proxy is not None else "-" for proxy in selected]


class TestTakesUdp:
    def test_a_dynamic_vendor_connector_with_http3_on_takes_udp_through_the_relay_its_provider_declares(
        self,
    ) -> None:
        snapshot = _feed().snapshot()
        view = snapshot.connector_view("udp")
        assert (
            view is not None and view.takes_udp and view.udp is not None and view.udp.port == 1080
        )
        static = snapshot.connector_view("static")
        assert static is not None and static.udp is None and not static.takes_udp

    def test_a_pooled_session_connector_takes_udp(self) -> None:
        feed = _feed()
        feed.connectors["udp"].config = {"num_proxies": 2, "session_duration_minutes": 10}
        view = feed.snapshot().connector_view("udp")
        assert view is not None and view.takes_udp

    def test_a_static_connector_with_http3_on_takes_none(self) -> None:
        feed = _feed()
        feed.connectors["static"].udp_enabled = True
        view = feed.snapshot().connector_view("static")
        assert view is not None and view.udp is None and not view.takes_udp

    def test_a_credential_changed_to_a_port_type_takes_none(self) -> None:
        """The connector keeps its switch until it is next saved; routing reads the proxy type as it is now, and a port
        type declares no relay."""
        feed = _feed()
        feed.credentials["cred-oxy"].config["proxy_type"] = "isp"
        view = feed.snapshot().connector_view("udp")
        assert view is not None and view.udp is None and not view.takes_udp

    def test_a_provider_that_declares_no_relay_takes_none(self) -> None:
        """HTTP/3 on, but the provider's YAML has no udp block (removed after the switch was saved, say)."""
        feed = _feed()
        feed.registry = default_registry()
        view = feed.snapshot().connector_view("udp")
        assert (
            view is not None
            and view.connector.udp_enabled
            and view.udp is None
            and not view.takes_udp
        )

    @pytest.mark.parametrize(
        "routing_config",
        [{"domain_whitelist": ["google.com"]}, {"domain_whitelist": 7}],
        ids=["whitelist", "unreadable"],
    )
    async def test_a_domain_whitelist_takes_none(self, routing_config: dict[str, object]) -> None:
        """The connector is picked before any datagram names a site; an unreadable routing config may hold a whitelist."""
        feed = _feed()
        feed.connectors["udp"].routing_config = routing_config
        router = feed.router()
        view = router.snapshot.connector_view("udp")
        assert view is not None and view.udp is not None and not view.takes_udp
        assert await router.select_proxy_for_project("p", udp=True) is None
        assert router.udp_domain_filter("udp") is None

    async def test_a_domain_blacklist_takes_udp_and_is_what_the_relay_checks_names_against(
        self,
    ) -> None:
        feed = _feed()
        feed.connectors["udp"].routing_config = {"domain_blacklist": ["bing.com"]}
        router = feed.router()

        view = router.snapshot.connector_view("udp")
        assert view is not None and view.takes_udp
        assert await _ids(router, 2, udp=True) == ["gw", "gw"]
        blacklist = router.udp_domain_filter("udp")
        assert blacklist is not None and blacklist.domain_blacklist == ["bing.com"]
        # Without a blacklist, or for a connector the snapshot does not have, there is nothing to check.
        assert router.udp_domain_filter("static") is None
        assert router.udp_domain_filter("gone") is None

    def test_http3_off_takes_none(self) -> None:
        feed = _feed()
        feed.connectors["udp"].udp_enabled = False
        view = feed.snapshot().connector_view("udp")
        assert view is not None and view.udp is None and not view.takes_udp


class TestRenderedPort:
    """A provider's YAML may give the UDP port as a template, so a connector changes it as it changes its TCP port."""

    @staticmethod
    def _feed(**config: object) -> FeedBuilder:
        """``_feed`` with Oxylabs' relay on ``{connector.udp_port|or:1080}``, the connector's config with ``config``."""
        feed = _feed(port="{connector.udp_port|or:1080}")
        feed.connectors["udp"].config = {**DYNAMIC, **config}
        return feed

    async def test_the_template_default_until_the_connector_gives_its_own_port(self) -> None:
        for config, port in (({}, 1080), ({"udp_port": 10800}, 10800)):
            router = self._feed(**config).router()
            view = router.snapshot.connector_view("udp")
            assert (
                view is not None
                and view.takes_udp
                and view.udp is not None
                and view.udp.port == port
            )
            selected = await router.select_proxy_for_project("p", "order-1", udp=True)
            assert selected is not None and router.udp_endpoint(selected).port == port

    @pytest.mark.parametrize("udp_port", [70000, "socks"])
    async def test_a_value_that_is_no_port_takes_no_udp_and_is_logged(
        self, udp_port: object
    ) -> None:
        """Lenient, as for an unreadable config: the snapshot is built, TCP keeps the connector, and UDP skips it."""
        feed = self._feed(udp_port=udp_port)

        with structlog.testing.capture_logs() as logs:
            router = feed.router()

        view = router.snapshot.connector_view("udp")
        assert (
            view is not None
            and view.connector.udp_enabled
            and view.udp is None
            and not view.takes_udp
        )
        assert await router.select_proxy_for_project("p", udp=True) is None
        assert "gw" in await _ids(router, 4)
        assert [
            (log["event"], log["connector_id"], log["error"])
            for log in logs
            if log["log_level"] == "warning"
        ] == [
            (
                "Connector UDP relay does not render; it takes no UDP",
                "udp",
                f"the UDP port renders to '{udp_port}', not a port from 1 to 65535",
            )
        ]


class TestUdpSelection:
    async def test_only_connectors_that_take_udp_serve_it(self) -> None:
        router = _feed().router()
        assert await _ids(router, 4, udp=True) == ["gw"] * 4
        assert sorted(await _ids(router, 4)) == ["gw", "gw", "s1", "s2"]

    async def test_nothing_that_takes_udp_is_none(self) -> None:
        feed = _feed()
        feed.connectors["udp"].udp_enabled = False
        router = feed.router()
        assert await router.select_proxy_for_project("p", udp=True) is None
        assert not await router.are_all_proxies_quarantined("p", udp=True)
        assert router.traffic_limit_status("p", udp=True) is None

    async def test_weights_split_over_the_connectors_that_take_udp(self) -> None:
        """Round robin's cadence over the UDP connectors alone: weights 1 and 3 give 1 and 3 of every 4."""
        feed = _feed(static_weight=50)
        feed.connectors["udp"].routing_config = {"weight": 3}
        feed.add(
            _oxylabs("udp2", udp_enabled=True, routing_config={"weight": 1}),
            _gateway_row("gw2", "udp2"),
        )
        router = feed.router()
        assert sorted(await _ids(router, 8, udp=True)) == ["gw"] * 6 + ["gw2"] * 2

    async def test_a_pinned_row_without_udp_fails_rather_than_moving(self) -> None:
        router = _feed().router()
        assert await router.select_proxy_for_project("p", pinned_proxy_id="s1", udp=True) is None
        assert not await router.are_all_proxies_quarantined("p", pinned_proxy_id="s1", udp=True)
        assert router.traffic_limit_status("p", pinned_proxy_id="s1", udp=True) is None
        pinned = await router.select_proxy_for_project("p", pinned_proxy_id="s1")
        assert pinned is not None and pinned.id == "s1"
        udp = await router.select_proxy_for_project("p", "order-1", pinned_proxy_id="gw", udp=True)
        assert udp is not None and udp.id == "gw"

    async def test_a_quarantine_or_traffic_limit_is_told_apart_among_udp_connectors(self) -> None:
        feed = _feed()
        feed.blocked_until["udp"] = utc_now() + timedelta(hours=1)
        router = feed.router()
        assert await router.select_proxy_for_project("p", udp=True) is None
        assert router.traffic_limit_status("p", udp=True) == 509
        # TCP still has the static connector.
        assert router.traffic_limit_status("p") is None

        exclusions = LocalExclusions()
        router = _feed().router(exclusions=exclusions)
        exclusions.quarantine("gw", utc_now() + timedelta(minutes=5))
        assert await router.select_proxy_for_project("p", udp=True) is None
        assert await router.are_all_proxies_quarantined("p", udp=True)
        assert not await router.are_all_proxies_quarantined("p")


class TestReservedCountries:
    """A reservation holds for UDP as for TCP: a reserved country's associations go only through the reserving
    connectors that take UDP, and none when none of them does, so the session's TCP and UDP never leave from two
    exits."""

    async def test_a_country_reserved_only_by_connectors_without_udp_takes_no_association(
        self, redis_client: RedisClient
    ) -> None:
        feed = _feed("sticky")
        feed.connectors["static"].routing_config = {"reserved_countries": ["GB"]}
        feed.proxies["s1"].metadata["country"] = "GB"
        router = feed.router(redis_client=redis_client)

        assert await router.select_proxy_for_project("p", "order-1", location=GB, udp=True) is None
        assert not router.has_udp_connector("p", GB)
        assert router.reserved_by("p", None, GB) == ["Static"]
        # Nothing was bound: the session's TCP goes where the reservation says.
        tcp = await router.select_proxy_for_project("p", "order-1", location=GB)
        assert tcp is not None and tcp.id == "s1"
        # Another country still takes associations.
        assert router.has_udp_connector("p", DE) and router.has_udp_connector("p", None)
        other = await router.select_proxy_for_project("p", "order-2", location=DE, udp=True)
        assert other is not None and other.id == "gw"

    async def test_a_country_reserved_by_a_udp_connector_fails_while_it_cannot_serve(self) -> None:
        feed = _feed()
        feed.connectors["udp"].routing_config = {"reserved_countries": ["GB"]}
        feed.add(_oxylabs("udp2", udp_enabled=True), _gateway_row("gw2", "udp2"))
        feed.connectors["udp"].enabled = False
        router = feed.router()
        assert await router.select_proxy_for_project("p", location=GB, udp=True) is None
        assert router.has_udp_connector("p", GB)
        assert router.reserved_by("p", None, GB) == ["udp"]
        # A country no one reserves goes to the other connector that takes UDP.
        other = await router.select_proxy_for_project("p", location=DE, udp=True)
        assert other is not None and other.id == "gw2"


class TestOnDemand:
    @staticmethod
    def _pool(feed: FeedBuilder, **fields: object) -> None:
        """An "All countries" Oxylabs pool ``pool`` with one slot of no country."""
        feed.add(
            _oxylabs("pool", config={"num_proxies": 2, "session_duration_minutes": 10}, **fields),
            healthy(
                Proxy(
                    id="px-aaa",
                    host="pr.oxylabs.io",
                    port=7777,
                    protocol=ProxyProtocol.HTTP,
                    username="customer-alice-sessid-aaa-sesstime-10",
                    password="{password}",
                    connector_id="pool",
                    metadata={
                        "provider": "oxylabs",
                        "proxy_type": "residential",
                        "session_id": "aaa",
                    },
                )
            ),
        )

    def _pool_only(self, **fields: object) -> FeedBuilder:
        """``_feed`` with the pool in place of the dynamic connector."""
        feed = _feed()
        del feed.connectors["udp"], feed.proxies["gw"]
        self._pool(feed, **fields)
        return feed

    async def test_a_country_only_a_pool_without_udp_covers_asks_for_nothing(self) -> None:
        on_demand = RecordingOnDemand()
        router = self._pool_only().router(on_demand=on_demand)
        assert await router.select_proxy_for_project("p", location=DE, udp=True) is None
        assert on_demand.requested == [] and on_demand.waits == []
        # A TCP request for it asks for the pool's group.
        assert await router.select_proxy_for_project("p", location=DE) is None
        assert on_demand.requested == [("pool", "DE")]

    async def test_a_pool_that_takes_udp_is_asked_for_its_group(self) -> None:
        on_demand = RecordingOnDemand()
        router = self._pool_only(udp_enabled=True).router(on_demand=on_demand)
        assert await router.select_proxy_for_project("p", location=DE, udp=True) is None
        assert on_demand.requested == [("pool", "DE")]


class TestHeldSessions:
    """Open decision 3: a session held where UDP cannot go is refused, never moved, so its TCP exit stays."""

    @staticmethod
    def _held(router: Router, session_id: str) -> str | None:
        strategy = router.strategy_for_project("p")
        assert isinstance(strategy, StickySessionStrategy)
        return strategy.bound_proxy_id(session_id)

    async def test_a_session_held_to_a_connector_without_udp_is_refused_and_keeps_its_binding(
        self, redis_client: RedisClient
    ) -> None:
        await redis_client.set_sticky_binding("p", "order-1", "s1")
        router = _feed("sticky").router(redis_client=redis_client)

        assert await router.select_proxy_for_project("p", "order-1", udp=True) is None
        assert await router.held_without_udp("p", "order-1") == "Static"
        await router.settle()
        stored = await redis_client.get_sticky_binding("p", "order-1")
        assert (
            stored is not None and stored.proxy_id == "s1" and self._held(router, "order-1") == "s1"
        )
        tcp = await router.select_proxy_for_project("p", "order-1")
        assert tcp is not None and tcp.id == "s1"

    async def test_a_session_held_where_udp_goes_is_not_refused(self) -> None:
        router = _feed("sticky").router()
        router.strategy_for_project("p").hold("order-1", "gw")
        assert await router.held_without_udp("p", "order-1") is None
        selected = await router.select_proxy_for_project("p", "order-1", udp=True)
        assert selected is not None and selected.id == "gw"

    async def test_a_dead_binding_holds_nothing(self) -> None:
        """A row that is unhealthy or retired holds no session, as for the other holds: the session is placed again."""
        exclusions = LocalExclusions()
        router = _feed("sticky").router(exclusions=exclusions)
        router.strategy_for_project("p").hold("order-1", "s1")
        exclusions.retire("s1")
        assert await router.held_without_udp("p", "order-1") is None
        selected = await router.select_proxy_for_project("p", "order-1", udp=True)
        assert (
            selected is not None and selected.id == "gw" and self._held(router, "order-1") == "gw"
        )

    async def test_without_a_session_or_with_a_pin_nothing_is_held(self) -> None:
        router = _feed("sticky").router()
        router.strategy_for_project("p").hold("order-1", "s1")
        assert await router.held_without_udp("p", None) is None
        pinned = await router.select_proxy_for_project(
            "p", "order-1", pinned_proxy_id="gw", udp=True
        )
        assert pinned is not None and pinned.id == "gw" and self._held(router, "order-1") == "s1"

    async def test_an_unbound_session_binds_to_a_udp_row_and_its_tcp_follows(self) -> None:
        # Weights that place this session on the static connector when TCP comes first.
        assert (await _ids(_feed("sticky", static_weight=100).router(), 1, "order-1"))[0] in {
            "s1",
            "s2",
        }
        router = _feed("sticky", static_weight=100).router()

        udp = await router.select_proxy_for_project("p", "order-1", udp=True)
        tcp = await router.select_proxy_for_project("p", "order-1")

        assert udp is not None and tcp is not None and udp.id == tcp.id == "gw"
        # One vendor session: the same rendered username on both legs.
        assert udp.username == tcp.username and udp.metadata["session_id"] in (udp.username or "")

    async def test_other_strategies_hold_no_session(self) -> None:
        router = _feed("round_robin").router()
        assert await router.held_without_udp("p", "order-1") is None
        assert await router.select_proxy_for_project("p", "order-1", udp=True) is not None

    async def test_a_live_associations_sweep_keeps_its_row_but_never_takes_back_a_session_tcp_moved(
        self, redis_client: RedisClient
    ) -> None:
        router = _feed("sticky").router(redis_client=redis_client)
        router.hold_session("p", "order-1", "gw")
        assert self._held(router, "order-1") == "gw"

        # A TCP request moved the session (its row rested, say): the association's next sweep leaves that be.
        router.strategy_for_project("p").hold(
            "order-1", "s1", redis_client=redis_client, project_id="p"
        )
        router.hold_session("p", "order-1", "gw")
        await router.settle()

        assert self._held(router, "order-1") == "s1"
        stored = await redis_client.get_sticky_binding("p", "order-1")
        assert stored is not None and stored.proxy_id == "s1"


class TestUdpEndpoint:
    async def test_the_rendered_session_on_the_vendors_udp_port(self) -> None:
        router = _feed(port=12000, username_suffix="-requireUdp-true").router()
        selected = await router.select_proxy_for_project("p", "order-1", location=DE, udp=True)
        assert selected is not None and selected.username is not None

        endpoint = router.udp_endpoint(selected)

        assert endpoint == UdpEndpoint(
            "pr.oxylabs.io", 12000, selected.username + "-requireUdp-true", "s3cret"
        )
        assert endpoint.username.startswith("customer-alice-cc-DE-sessid-")

    async def test_a_username_past_255_bytes_is_refused(self) -> None:
        router = _feed(username_suffix="-" + "x" * 240).router()
        selected = await router.select_proxy_for_project("p", "order-1", udp=True)
        assert selected is not None
        with pytest.raises(ValueError, match="255 bytes"):
            router.udp_endpoint(selected)

    async def test_a_connector_that_stopped_taking_udp_is_refused(self) -> None:
        feed = _feed()
        router = feed.router()
        selected = await router.select_proxy_for_project("p", "order-1", udp=True)
        assert selected is not None
        feed.connectors["udp"].udp_enabled = False
        router.swap(feed.snapshot(previous=router.snapshot))
        with pytest.raises(ValueError, match="takes no UDP"):
            router.udp_endpoint(selected)

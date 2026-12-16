# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The gateway's router: which proxy a request goes through, from the applied routing snapshot and what only this gateway knows.

Eligibility comes first, exit reputation's avoids among it, then the project's strategy picks the connector by weight
(under exit reputation, the effective weight for the request's site) and the proxy inside it.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Callable, Mapping
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, NamedTuple, Protocol

import structlog

from api.core import utc_now
from api.core.logging import error_text
from api.feed.sections import resolve_credentials
from api.geo.models import LocationRules, eligible_under
from api.models.connect import ConnectPlace, ConnectRoute
from api.models.connector import DEFAULT_ROUTING_WEIGHT, DEFAULT_TRAFFIC_LIMIT_STATUS, RoutingConfig
from api.models.location import LocationTarget
from api.models.project import Project
from api.models.proxy import Proxy, ProxyStatus
from api.providers.sdk.strategies import META_SESSION_ID
from api.reputation.site import site_of
from api.reputation.weight import ConnectorReputation, ReputationRule
from api.routing.exclusions import LocalExclusions
from api.routing.snapshot import ConnectorView, RoutingSnapshot
from api.strategies import ProxyGroup, RoutingStrategy, get_strategy

if TYPE_CHECKING:
    from api.db.redis import RedisClient
    from api.routing.inflight import InFlight
    from api.routing.outcomes import LocalOutcomes

logger = structlog.get_logger()

# How long a request for a country no slot group serves yet waits for the
# group to arrive through the feed, in seconds. Each hand-off on the way
# (the job, the insert's change entry, the feed's entry) wakes its reader
# within milliseconds, so the wait is the provision job and the controller's
# compile: about a second with an idle worker, longer when the controller
# compiled within the last feed_compile_interval or compiles a large install;
# past this the request gets the refusal a country nothing serves gets. It is
# also how long an ask for a group stands: a group not there by then is asked
# for again by the next request that misses it.
ON_DEMAND_WAIT_SECONDS = 5.0


class OnDemand(Protocol):
    """How the router gets a country slot group a pool lacks: ask for it, then wait for the feed to bring it."""

    async def request(self, connector_id: str, country: str) -> None:
        """Ask for the connector's slot group for ``country`` (a ``provision`` job)."""
        ...

    async def wait(self, predicate: Callable[[RoutingSnapshot], bool], timeout: float) -> bool:
        """Wait until an applied snapshot satisfies ``predicate``, at most ``timeout`` seconds; whether one did."""
        ...


class _NoOnDemand:
    """For a router that cannot wait for the feed (the api's previews): nothing is asked for, nothing arrives."""

    async def request(self, connector_id: str, country: str) -> None:
        return None

    async def wait(self, predicate: Callable[[RoutingSnapshot], bool], timeout: float) -> bool:
        return False


class _Ask(NamedTuple):
    """One ask for a slot group: when it was made (monotonic seconds) and the request for the job."""

    at: float
    task: asyncio.Task[None]


_NO_FACTORS: Mapping[str, float] = MappingProxyType({})


class RequestReputation(NamedTuple):
    """What a project's exit reputation says about one request's site now: the rows kept away from it, the factors
    of its dynamic connectors there, read at the request's place (its ``LocationTarget`` key, "" for none), and the
    project's rule for weighing them against the best one."""

    site: str | None = None
    place: str = ""
    avoided: frozenset[str] = frozenset()
    factors: Mapping[str, Mapping[str, float]] = MappingProxyType({})
    rule: ReputationRule = ReputationRule()

    def of(self, view: ConnectorView, usable: int, avoided: int) -> ConnectorReputation:
        """A connector's reputation for the request (:class:`ConnectorReputation`): a dynamic one's by its block rate at
        the request's place, one with IPs' by the share of its ``usable + avoided`` eligible rows still usable."""
        if view.dynamic:
            return ConnectorReputation.by_block_rate(self.factors.get(view.connector.id, _NO_FACTORS), self.place)
        return ConnectorReputation.by_usable_ips(usable, usable + avoided)


# A request whose project's exit reputation does not avoid, or that names no site.
_UNRATED = RequestReputation()
# The connectors of such a request: none rated.
_NOT_RATED: Mapping[str, ConnectorReputation] = MappingProxyType({})


class AvoidedSite(NamedTuple):
    """Why exit reputation refused a request: the site, and the exit IP of the row a session is held to when that is
    why (a project that does not move refused sessions)."""

    site: str
    session_exit: str | None = None


class UdpEndpoint(NamedTuple):
    """Where a UDP association's vendor leg goes: the vendor's SOCKS5 port on the host of the selected row, with the
    row's vendor session as the username the port takes."""

    host: str
    port: int
    username: str
    password: str


class Router:
    """Selects the proxy for each request from the applied snapshot; one per gateway, swapped on every feed apply.

    Everything but the snapshot may be left out, routing then as a fresh gateway without Redis would, for the api's previews.

    Args:
        snapshot: what to route on until the first ``swap``.
        redis_client: where sticky bindings live; None keeps them to this process.
        default_strategy: the strategy of a project the snapshot does not hold.
    """

    def __init__(
        self,
        snapshot: RoutingSnapshot,
        *,
        exclusions: LocalExclusions | None = None,
        inflight: InFlight | None = None,
        outcomes: LocalOutcomes | None = None,
        on_demand: OnDemand | None = None,
        redis_client: RedisClient | None = None,
        default_strategy: str = "round_robin",
    ) -> None:
        self._snapshot = snapshot
        self._exclusions = exclusions if exclusions is not None else LocalExclusions()
        self._inflight = inflight
        self._outcomes = outcomes
        self._on_demand: OnDemand = on_demand if on_demand is not None else _NoOnDemand()
        self._redis = redis_client
        self._default = get_strategy(default_strategy, inflight=inflight, outcomes=outcomes)
        # Project id -> (the routing_strategy it was built for, the strategy), kept across swaps.
        self._strategies: dict[str, tuple[str, RoutingStrategy]] = {}
        # (connector id, country) -> this gateway's last ask for that slot group,
        # until the group arrives or a newer ask replaces it.
        self._asks: dict[tuple[str, str], _Ask] = {}

    @property
    def snapshot(self) -> RoutingSnapshot:
        """The snapshot routing reads now."""
        return self._snapshot

    def swap(self, snapshot: RoutingSnapshot) -> None:
        """Route on ``snapshot`` from now on, keeping each project's strategy state wherever it still applies.

        Per-connector state goes with the connectors the snapshot no longer has, and an ask for a slot group once the
        group is here or the ask is too old to hold back a new one.
        """
        previous, self._snapshot = self._snapshot, snapshot
        for project_id in [pid for pid in self._strategies if snapshot.project(pid) is None]:
            del self._strategies[project_id]
        for connector_id in previous.connector_ids - snapshot.connector_ids:
            self._default.forget_group(connector_id)
            for _, strategy in self._strategies.values():
                strategy.forget_group(connector_id)
        now = time.monotonic()
        self._asks = {
            key: ask
            for key, ask in self._asks.items()
            if not snapshot.has_geo_group(*key) and (not ask.task.done() or now - ask.at < ON_DEMAND_WAIT_SECONDS)
        }

    async def settle(self) -> None:
        """Wait for the writes each strategy has under way; the gateway calls it once its listeners are closed."""
        for _, strategy in list(self._strategies.values()):
            await strategy.settle()
        await self._default.settle()

    # --- Lookups ----------------------------------------------------------------------------

    def get_project(self, project_id: str) -> Project | None:
        return self._snapshot.project(project_id)

    def get_project_by_username(self, username: str) -> Project | None:
        """The project a proxy client authenticates as; ``username`` carries no routing suffixes."""
        return self._snapshot.project_by_username(username)

    def get_proxy(self, proxy_id: str) -> Proxy | None:
        """A proxy of the applied feed; None when the feed lacks it or this gateway retired it.

        The exit verifier reads None as "the slot left the pool while it was
        being checked", so a slot preflight retired answers None at once.
        """
        if self._exclusions.is_retired(proxy_id):
            return None
        return self._snapshot.proxy(proxy_id)

    def declared_countries(self, connector_id: str) -> list[str]:
        """The countries a connector declares; empty when it declares none or is unknown."""
        view = self._snapshot.connector_view(connector_id)
        return list(view.declared_countries) if view is not None else []

    def strategy_for_project(self, project_id: str) -> RoutingStrategy:
        """The routing strategy in force for a project: the one the feed names, or the default for a project the snapshot does not hold."""
        project = self._snapshot.project(project_id)
        if project is None:
            return self._default
        held = self._strategies.get(project_id)
        if held is not None and held[0] == project.routing_strategy:
            return held[1]
        strategy = get_strategy(project.routing_strategy, inflight=self._inflight, outcomes=self._outcomes)
        self._strategies[project_id] = (project.routing_strategy, strategy)
        return strategy

    def is_traffic_blocked(self, connector_id: str) -> bool:
        """Whether the connector's traffic limit holds it back now; running transfers ask this too."""
        return self._snapshot.is_traffic_blocked(connector_id)

    # --- Selection --------------------------------------------------------------------------

    async def select_proxy_for_project(
        self,
        project_id: str,
        session_id: str | None = None,
        target_host: str | None = None,
        location: LocationTarget | None = None,
        exclude: frozenset[str] | None = None,
        exclude_connectors: frozenset[str] | None = None,
        pinned_proxy_id: str | None = None,
        *,
        udp: bool = False,
    ) -> Proxy | None:
        """The proxy for one request of the project, credentials filled in; None when nothing serves it.

        A sticky session held to its quarantined proxy (``sticky_quarantine``) gets None, a 429, as does one held to
        its proxy avoided for the site (``location_session_move`` off), a 502; and only a ``-cc-`` request, never a
        state or city, may wait for an on-demand country group.

        Args:
            target_host: the destination; under exit reputation its site keeps avoided rows out and weighs the
                connectors by their reputation there.
            session_id: the client's ``-sessid-``, which sticky projects route by and a dynamic gateway's session derives from.
            exclude: proxies dropped before the strategy runs (preflight's retry); a session bound to one is re-bound.
            exclude_connectors: connectors whose proxies are all dropped the same way (preflight's retry after a vendor's 4xx).
            pinned_proxy_id: the client's ``-prxy-``: that proxy when it is eligible, else None, whatever the strategy
                and the session's binding say.
            udp: a UDP association: only connectors that take UDP serve it, and a session held to a connector that
                does not gets None (:meth:`held_without_udp`) rather than a move its TCP would follow.
        """
        if pinned_proxy_id is None and await self._is_sticky_quarantine_blocked(project_id, session_id):
            return None
        target = location or None
        snapshot = self._snapshot
        if (
            udp
            and pinned_proxy_id is None
            and await self._held_without_udp(snapshot, project_id, session_id) is not None
        ):
            return None
        reputation = self._site_reputation(snapshot, project_id, target_host, target)
        if pinned_proxy_id is None and (
            await self._sticky_avoid_hold(snapshot, project_id, session_id, reputation) is not None
        ):
            return None
        avoided: Counter[str] = Counter()
        routable = self._eligible_proxies(
            snapshot, project_id, target_host, target,
            include_quarantined=False, pinned_proxy_id=pinned_proxy_id, avoided=reputation.avoided, left_out=avoided,
            udp=udp,
        )
        if (
            not routable
            and pinned_proxy_id is None
            and target is not None
            and target.country
            and not target.below_country
            and await self._await_country_group(snapshot, project_id, target_host, target.country, udp=udp)
        ):
            snapshot = self._snapshot
            reputation = self._site_reputation(snapshot, project_id, target_host, target)
            avoided.clear()
            routable = self._eligible_proxies(
                snapshot, project_id, target_host, target,
                include_quarantined=False, avoided=reputation.avoided, left_out=avoided, udp=udp,
            )
        if exclude:
            routable = [proxy for proxy in routable if proxy.id not in exclude]
        if exclude_connectors:
            routable = [proxy for proxy in routable if proxy.connector_id not in exclude_connectors]
        if pinned_proxy_id is not None:
            # The strategy is not asked, so a sticky session's binding is neither read nor moved.
            selected = routable[0] if routable else None
        else:
            # The connector by routing weight, effective under exit reputation, then the proxy inside it. Sticky
            # reads and writes its Redis binding inside; the others need no I/O.
            selected = await self.strategy_for_project(project_id).select_weighted(
                self._groups(snapshot, routable, reputation, avoided),
                session_id,
                redis_client=self._redis,
                project_id=project_id,
            )
        if selected is None or not selected.is_dynamic_gateway:
            return selected
        return self._render(snapshot, selected, project_id, session_id, target)

    async def are_all_proxies_quarantined(
        self,
        project_id: str,
        target_host: str | None = None,
        session_id: str | None = None,
        location: LocationTarget | None = None,
        pinned_proxy_id: str | None = None,
        *,
        udp: bool = False,
    ) -> bool:
        """Whether a request found nothing because of rate-limit quarantines (429), not because nothing serves it (502).

        True when the session is held to its quarantined sticky proxy, or every row that would serve it is quarantined;
        a retired slot is gone, not resting. A pinned request asks about its one proxy only.
        """
        if pinned_proxy_id is None and await self._is_sticky_quarantine_blocked(project_id, session_id):
            return True
        snapshot = self._snapshot
        target = location or None
        candidates = self._eligible_proxies(
            snapshot, project_id, target_host, target,
            include_quarantined=True, pinned_proxy_id=pinned_proxy_id, udp=udp,
        )
        return bool(candidates) and all(self._is_quarantined(snapshot, proxy.id) for proxy in candidates)

    async def avoided_site(
        self,
        project_id: str,
        target_host: str | None = None,
        session_id: str | None = None,
        location: LocationTarget | None = None,
        pinned_proxy_id: str | None = None,
        *,
        udp: bool = False,
    ) -> AvoidedSite | None:
        """Why a request found nothing, when exit reputation is why (a 502): every row that would serve it is avoided
        for its site, or the session is held to its row avoided there, whose exit IP it names; None otherwise.

        Asked after the quarantines and the traffic limits, so a row resting or held back is not counted. A pinned
        request asks about its one proxy only.
        """
        snapshot = self._snapshot
        target = location or None
        reputation = self._site_reputation(snapshot, project_id, target_host, target)
        if reputation.site is None or not reputation.avoided:
            return None
        if pinned_proxy_id is None:
            held = await self._sticky_avoid_hold(snapshot, project_id, session_id, reputation)
            if held is not None:
                return AvoidedSite(reputation.site, held.static_exit_ip)
        candidates = self._eligible_proxies(
            snapshot, project_id, target_host, target,
            include_quarantined=False, pinned_proxy_id=pinned_proxy_id, udp=udp,
        )
        if candidates and all(proxy.id in reputation.avoided for proxy in candidates):
            return AvoidedSite(reputation.site)
        return None

    def traffic_limit_status(
        self,
        project_id: str,
        target_host: str | None = None,
        location: LocationTarget | None = None,
        pinned_proxy_id: str | None = None,
        *,
        udp: bool = False,
    ) -> int | None:
        """The status to answer with when only connectors over their traffic limit could serve the request.

        None when some connector is still eligible or none would be even without the blocks (a 502), and 509 when the
        blocked connectors disagree, since it cannot be mistaken for anything else.
        """
        snapshot = self._snapshot
        target = location or None
        if self._eligible_proxies(
            snapshot, project_id, target_host, target,
            include_quarantined=True, pinned_proxy_id=pinned_proxy_id, udp=udp,
        ):
            return None
        held_back = self._eligible_proxies(
            snapshot, project_id, target_host, target,
            include_quarantined=True, include_traffic_blocked=True, pinned_proxy_id=pinned_proxy_id, udp=udp,
        )
        statuses: set[int] = set()
        for connector_id in {proxy.connector_id for proxy in held_back}:
            view = snapshot.connector_view(connector_id)
            if view is not None and snapshot.is_traffic_blocked(connector_id):
                statuses.add(view.traffic.limit_status)
        if not statuses:
            return None
        return statuses.pop() if len(statuses) == 1 else DEFAULT_TRAFFIC_LIMIT_STATUS

    async def held_without_udp(self, project_id: str, session_id: str | None) -> str | None:
        """The name of the connector the session is held to when it takes no UDP, which refuses the session's UDP
        request; None when the session is held nowhere, or where UDP goes."""
        view = await self._held_without_udp(self._snapshot, project_id, session_id)
        return view.connector.name if view is not None else None

    def has_udp_connector(self, project_id: str, location: LocationTarget | None = None) -> bool:
        """Whether a connector that may serve ``location`` takes UDP, taking requests now or not: one reserving its
        country when any does, else any of the project's. Without one, UDP requests for it are refused by design rather
        than for want of a proxy."""
        snapshot = self._snapshot
        country = location.country if location is not None else None
        views = self._reserved_for(snapshot, project_id, None, country) or snapshot.connector_views(project_id)
        return any(view.takes_udp for view in views)

    def takes_udp(self, connector_id: str) -> bool:
        """Whether the connector takes UDP in the snapshot in force, which a running association asks at each flush."""
        view = self._snapshot.connector_view(connector_id)
        return view is not None and view.takes_udp

    def udp_domain_filter(self, connector_id: str) -> RoutingConfig | None:
        """The connector's routing config in the snapshot in force when it lists domains to block, which a running
        association checks its QUIC connections' site names against; None without a blacklist."""
        view = self._snapshot.connector_view(connector_id)
        routing = view.routing if view is not None else None
        return routing if routing is not None and routing.domain_blacklist else None

    def hold_session(self, project_id: str, session_id: str, proxy_id: str) -> None:
        """Keep the session's binding to ``proxy_id`` fresh, as a request through it would: a live association's, so a
        session that moved to HTTP/3 keeps its proxy for its next TCP request. A binding a TCP request moved to another
        proxy meanwhile is left as it is."""
        self.strategy_for_project(project_id).keep(session_id, proxy_id, redis_client=self._redis, project_id=project_id)

    # --- Previews ---------------------------------------------------------------------------

    def get_routable_proxies_for_project(
        self,
        project_id: str,
        target_host: str | None = None,
        location: LocationTarget | None = None,
    ) -> list[Proxy]:
        """The proxies a request may be routed to now, before the strategy picks one, by the eligibility of selection.

        Quarantined and retired rows are out, as are rows exit reputation keeps away from the host's site, and without a
        location so are the on-demand groups of "All countries" pools.
        """
        target = location or None
        snapshot = self._snapshot
        avoided = self._site_reputation(snapshot, project_id, target_host, target).avoided
        return self._eligible_proxies(
            snapshot, project_id, target_host, target, include_quarantined=False, avoided=avoided
        )

    def group_by_connector(self, proxies: list[Proxy]) -> list[ProxyGroup]:
        """Proxies grouped per connector, each group carrying its connector's routing weight.

        Groups keep the order in which their connectors first appear; a
        connector the snapshot does not know gets the default weight.
        """
        return self._groups(self._snapshot, proxies)

    def route_preview(self, project_id: str, location: LocationTarget | None) -> list[ConnectRoute]:
        """The connectors a request for ``location`` would be spread over now, each with its share by routing weight.

        Nothing is selected or provisioned; when nothing serves a country, the pools that would provision it are listed,
        marked ``on_demand``, and no destination filter applies.
        """
        snapshot = self._snapshot
        target = location or None
        by_connector: dict[str, list[Proxy]] = {}
        for proxy in self._eligible_proxies(snapshot, project_id, None, target, include_quarantined=False):
            by_connector.setdefault(proxy.connector_id, []).append(proxy)
        wanted = target.country if target is not None and not target.below_country and not by_connector else None
        if wanted is not None:
            views = self._on_demand_pools(snapshot, project_id, None, wanted)
        else:
            enabled = self._enabled_connectors(snapshot, project_id, None, target.country if target is not None else None)
            views = [view for view in enabled if view.connector.id in by_connector]
        total = sum(max(view.weight, 1) for view in views)
        return [
            ConnectRoute(
                connector_id=view.connector.id,
                connector_name=view.connector.name,
                dynamic=any(proxy.is_dynamic_gateway for proxy in by_connector.get(view.connector.id, ())),
                on_demand=wanted is not None,
                udp=view.takes_udp,
                proxies=len(by_connector.get(view.connector.id, ())),
                share=max(view.weight, 1) / total,
            )
            for view in views
        ]

    def served_places(self, project_id: str, limit: int = 200) -> tuple[list[str], bool, list[ConnectPlace]]:
        """What a client of the project can ask for now, as hints: ``(countries, any_country, places)``.

        ``any_country`` says a country nobody lists is served too, and places are the states and cities healthy fixed
        exits are in, busiest first, at most ``limit``. A country other connectors reserve is no connector's to hint.
        """
        snapshot = self._snapshot
        countries: set[str] = set()
        any_country = False
        places: Counter[tuple[str, str | None, str | None]] = Counter()

        def held_elsewhere(view: ConnectorView, country: str) -> bool:
            holders = self._reserved_for(snapshot, project_id, None, country)
            return bool(holders) and view not in holders

        for view in self._enabled_connectors(snapshot, project_id, None):
            countries.update(country for country in view.declared_countries if not held_elsewhere(view, country))
            any_country = any_country or view.accepts_request_country
            for proxy in view.proxies:
                if proxy.status != ProxyStatus.HEALTHY or self._is_excluded(snapshot, proxy.id):
                    continue
                if proxy.is_dynamic_gateway:
                    any_country = any_country or not view.declared_countries
                    continue
                country = proxy.country
                if country is None or country in view.excluded or held_elsewhere(view, country):
                    continue
                countries.add(country)
                state, city = proxy.state_code, proxy.city_slug
                if (state or city) and not proxy.metadata.get(META_SESSION_ID):
                    places[(country, state, city)] += 1
        return (
            sorted(countries),
            any_country,
            [
                ConnectPlace(country=country, state=state, city=city, proxies=count)
                for (country, state, city), count in places.most_common(limit)
            ],
        )

    def countries_in_play(self, project_id: str) -> list[str]:
        """Every country a connector of the project lists, reserves or excludes, or holds an exit in; sorted."""
        countries: set[str] = set()
        for view in self._snapshot.connector_views(project_id):
            if view.connector.pending_deletion:
                continue
            countries.update(view.declared_countries, view.reserved, view.excluded)
            countries.update(country for proxy in view.proxies if (country := proxy.country) is not None)
        return sorted(countries)

    def reserved_by(self, project_id: str, target_host: str | None, location: LocationTarget | None) -> list[str]:
        """The names of the connectors holding a request's country for its host, for its refusal; empty when none do."""
        country = location.country if location is not None else None
        return [view.connector.name for view in self._reserved_for(self._snapshot, project_id, target_host, country)]

    # --- Eligibility ------------------------------------------------------------------------
    #
    # A connector declares the countries its proxies exit from (``countries``
    # on static and cloud connectors, the provider's country field on
    # descriptor connectors). Given a requested country:
    #   - connectors declaring countries serve it only if they declare it;
    #   - a proxy with a known exit country (vendor-reported ``country`` or the
    #     ``geo`` it was provisioned for) must match exactly;
    #   - a proxy with no known country is eligible only through its
    #     connector's list;
    #   - descriptor pools whose credentials carry a country and declare none
    #     ("All countries") get a slot group for the country on demand;
    #   - a dynamic-sessions gateway row serves any country its connector
    #     allows (every country when it declares none): the code is rendered
    #     into the vendor credentials per request, so nothing is provisioned.
    # A country some connectors reserve, for a host their domain filters let
    # through, is served by those connectors alone: when none of them can
    # serve it (disabled, over its traffic limit, quarantined), the request
    # fails rather than going to the others. A connector excluding a country
    # never serves it, and its exits known to be there take no traffic.
    # Without a requested country every proxy is eligible, except the on-demand
    # groups of "All countries" pools, which keep serving only the clients that
    # asked for their country, and the exits of reserved countries.
    # A state or city below the country is served only by dynamic-sessions
    # gateways whose descriptor renders it and by fixed exits whose known
    # region and city match; nothing is provisioned for it.
    # A UDP association is served only by connectors that take UDP
    # (``ConnectorView.takes_udp``). A reservation holds for it as for TCP:
    # a country reserved only by connectors that take no UDP takes no
    # association, so a session's UDP never leaves from another exit than
    # its TCP.

    def _enabled_connectors(
        self,
        snapshot: RoutingSnapshot,
        project_id: str,
        target_host: str | None,
        country: str | None = None,
        *,
        include_traffic_blocked: bool = False,
        udp: bool = False,
    ) -> list[ConnectorView]:
        """The project's connectors that take requests and let ``target_host`` through, and UDP for ``udp``; only those
        holding ``country`` for the request when any do.

        A connector held back by its traffic limit is left out unless
        ``include_traffic_blocked`` asks for it, to tell "over the limit" from
        "nothing configured" when a request finds no proxy.
        """
        views = self._reserved_for(snapshot, project_id, target_host, country) or snapshot.connector_views(project_id)
        return [
            view
            for view in views
            if self._takes(snapshot, view, target_host, include_traffic_blocked=include_traffic_blocked, udp=udp)
        ]

    @staticmethod
    def _reserved_for(
        snapshot: RoutingSnapshot, project_id: str, target_host: str | None, country: str | None
    ) -> list[ConnectorView]:
        """The connectors reserving ``country`` whose domain filter lets ``target_host`` through, taking requests or not."""
        if not country:
            return []
        return [
            view
            for view in snapshot.reserving(project_id, country)
            if not target_host or view.allows_host(target_host)
        ]

    @staticmethod
    def _takes(
        snapshot: RoutingSnapshot,
        view: ConnectorView,
        target_host: str | None,
        *,
        include_traffic_blocked: bool,
        udp: bool = False,
    ) -> bool:
        """Whether the connector takes requests, lets ``target_host`` through and, for ``udp``, takes UDP, as
        ``_enabled_connectors`` keeps it."""
        return (
            view.takes_requests
            and (not target_host or view.allows_host(target_host))
            and (not udp or view.takes_udp)
            and (include_traffic_blocked or not snapshot.is_traffic_blocked(view.connector.id))
        )

    def _eligible_proxies(
        self,
        snapshot: RoutingSnapshot,
        project_id: str,
        target_host: str | None,
        target: LocationTarget | None,
        *,
        include_quarantined: bool,
        include_traffic_blocked: bool = False,
        pinned_proxy_id: str | None = None,
        avoided: frozenset[str] = frozenset(),
        left_out: Counter[str] | None = None,
        udp: bool = False,
    ) -> list[Proxy]:
        """Healthy proxies a request for ``target`` may use, after domain, UDP and location filtering and the project's
        rules.

        A state or city keeps the dynamic gateways that render it and the fixed exits known to be there. A pinned
        request keeps its one proxy, if that one passes. ``avoided`` rows, those exit reputation keeps away from the
        request's site, are left out last, each counted in ``left_out`` by connector: what was eligible but for that.
        """
        wanted = target.country if target is not None else None
        project = snapshot.project(project_id)
        rules = project.location_rules if project is not None else LocationRules()
        if pinned_proxy_id is not None:
            return self._pinned(
                snapshot, project_id, target_host, target, rules, pinned_proxy_id,
                include_quarantined=include_quarantined, include_traffic_blocked=include_traffic_blocked,
                avoided=avoided, udp=udp,
            )
        excluded = self._excluded(snapshot, include_quarantined=include_quarantined)
        eligible: list[Proxy] = []
        for view in self._enabled_connectors(
            snapshot, project_id, target_host, wanted, include_traffic_blocked=include_traffic_blocked, udp=udp
        ):
            for proxy in view.candidates(wanted or None, rules):
                if proxy.id in excluded:
                    continue
                if target is not None and target.below_country and not self._serves_place(view, proxy, rules, target):
                    continue
                if proxy.id in avoided:
                    if left_out is not None:
                        left_out[view.connector.id] += 1
                    continue
                eligible.append(proxy)
        return eligible

    def _pinned(
        self,
        snapshot: RoutingSnapshot,
        project_id: str,
        target_host: str | None,
        target: LocationTarget | None,
        rules: LocationRules,
        proxy_id: str,
        *,
        include_quarantined: bool,
        include_traffic_blocked: bool,
        avoided: frozenset[str],
        udp: bool,
    ) -> list[Proxy]:
        """The pinned proxy alone, looked up by id, when it passes every check ``_eligible_proxies`` makes; else nothing.

        Without a country it may be a slot of an "All countries" pool's on-demand group, which untargeted traffic keeps off.
        """
        proxy = snapshot.proxy(proxy_id)
        view = snapshot.connector_view(proxy.connector_id) if proxy is not None else None
        if proxy is None or view is None or view.connector.project_id != project_id:
            return []
        if not self._takes(snapshot, view, target_host, include_traffic_blocked=include_traffic_blocked, udp=udp):
            return []
        country = target.country if target is not None else None
        reserved = self._reserved_for(snapshot, project_id, target_host, country)
        if reserved and view not in reserved:
            return []
        if self._exclusions.is_retired(proxy.id) or (not include_quarantined and self._is_quarantined(snapshot, proxy.id)):
            return []
        if proxy.id in avoided:
            return []
        if not view.can_serve(proxy, country, rules, pinned=True):
            return []
        if target is not None and target.below_country and not self._serves_place(view, proxy, rules, target):
            return []
        return [proxy]

    def _excluded(self, snapshot: RoutingSnapshot, *, include_quarantined: bool) -> set[str]:
        """The proxies no request may use now: retired on this gateway, and quarantined unless included."""
        excluded = self._exclusions.retired_ids()
        if not include_quarantined:
            now = utc_now()
            excluded |= self._exclusions.quarantined_ids()
            excluded.update(proxy_id for proxy_id, until in snapshot.quarantined.items() if until > now)
        return excluded

    @staticmethod
    def _serves_place(view: ConnectorView, proxy: Proxy, rules: LocationRules, target: LocationTarget) -> bool:
        """Whether a row serves the state or city ``target`` names: rendered there, or known to be there."""
        if not eligible_under(rules, proxy.metadata, target):
            return False
        return view.serves_location(target) if proxy.is_dynamic_gateway else proxy.location_matches(target)

    def _is_quarantined(self, snapshot: RoutingSnapshot, proxy_id: str) -> bool:
        """Whether a rate-limit quarantine holds the proxy now: this gateway's own trip, or the feed's."""
        if self._exclusions.quarantined_until(proxy_id) is not None:
            return True
        until = snapshot.quarantined.get(proxy_id)
        return until is not None and until > utc_now()

    def _is_excluded(self, snapshot: RoutingSnapshot, proxy_id: str) -> bool:
        """Whether the proxy is out of routing on this gateway now: retired, or quarantined."""
        return self._exclusions.is_retired(proxy_id) or self._is_quarantined(snapshot, proxy_id)

    @staticmethod
    def _site_reputation(
        snapshot: RoutingSnapshot, project_id: str, target_host: str | None, target: LocationTarget | None
    ) -> RequestReputation:
        """What the project's exit reputation says now about ``target_host`` as a site (:func:`site_of`), for a request
        naming ``target``: nothing unless the project avoids."""
        project = snapshot.project(project_id)
        if project is None or not target_host or not project.exit_reputation.avoids:
            return _UNRATED
        site = site_of(target_host)
        if site is None:
            return _UNRATED
        return RequestReputation(
            site,
            target.key if target is not None else "",
            snapshot.avoided(project_id, site, utc_now()),
            snapshot.factors(project_id, site),
            ReputationRule.of(project),
        )

    @staticmethod
    def _groups(
        snapshot: RoutingSnapshot,
        proxies: list[Proxy],
        reputation: RequestReputation = _UNRATED,
        avoided: Mapping[str, int] | None = None,
    ) -> list[ProxyGroup]:
        """The proxies by connector, in the order the connectors first appear, each group weighted by its connector's
        routing weight; for a request with a site in a project that avoids, the effective weight there (``avoided``:
        each connector's eligible rows left out for the site), marked lowered where it is under the configured one.

        Every connector of the request is rated before any group is made: the project's rule weighs each dynamic one
        against the best of them.
        """
        rows: dict[str, list[Proxy]] = {}
        for proxy in proxies:
            rows.setdefault(proxy.connector_id, []).append(proxy)
        rated: Mapping[str, ConnectorReputation] = _NOT_RATED
        if reputation.site is not None:
            rated = reputation.rule.apply(
                {
                    connector_id: reputation.of(
                        view, len(members), avoided.get(connector_id, 0) if avoided is not None else 0
                    )
                    for connector_id, members in rows.items()
                    if (view := snapshot.connector_view(connector_id)) is not None
                }
            )
        groups: list[ProxyGroup] = []
        for connector_id, members in rows.items():
            view = snapshot.connector_view(connector_id)
            if view is None:
                groups.append(ProxyGroup(key=connector_id, weight=DEFAULT_ROUTING_WEIGHT, proxies=members))
                continue
            weight: float = view.weight
            lowered = False
            judged = rated.get(connector_id)
            if judged is not None:
                weight, lowered = judged.weight(weight), judged.lowers
            groups.append(
                ProxyGroup(key=connector_id, weight=weight, proxies=members, members=view.proxies, lowered=lowered)
            )
        return groups

    # --- On-demand country groups -----------------------------------------------------------

    def _on_demand_pools(
        self, snapshot: RoutingSnapshot, project_id: str, target_host: str | None, country: str, *, udp: bool = False
    ) -> list[ConnectorView]:
        """The "All countries" pools holding no row of a ``country`` slot group, and taking UDP for ``udp``: the misses
        the feed may fill."""
        return [
            view
            for view in self._enabled_connectors(snapshot, project_id, target_host, country, udp=udp)
            if view.accepts_request_country and view.names_country(country) and not view.has_geo_group(country)
        ]

    async def _await_country_group(
        self, snapshot: RoutingSnapshot, project_id: str, target_host: str | None, country: str, *, udp: bool
    ) -> bool:
        """Ask for the missing slot groups of ``country`` and wait for one to arrive; whether one did.

        Requests that miss a group while an ask for it stands share the ask and its outcome, and one that failed refuses
        them all at once. A UDP request asks only for groups of pools that take UDP.
        """
        pools = [
            view.connector.id for view in self._on_demand_pools(snapshot, project_id, target_host, country, udp=udp)
        ]
        if not pools:
            return False
        try:
            # Shielded: a request that goes away must not cancel the ask the others share.
            await asyncio.gather(*(asyncio.shield(self._ask(connector_id, country)) for connector_id in pools))
        except Exception:
            # Logged once per failed ask, where it fails (``_asked``).
            return False
        arrived = await self._on_demand.wait(
            lambda applied: any(applied.has_geo_group(connector_id, country) for connector_id in pools),
            ON_DEMAND_WAIT_SECONDS,
        )
        if not arrived:
            logger.debug("Country slot group did not arrive in time", project_id=project_id, country=country)
        return arrived

    def _ask(self, connector_id: str, country: str) -> asyncio.Task[None]:
        """The ask for one slot group that stands: the one under way or made within a wait, else a new one."""
        key = (connector_id, country)
        now = time.monotonic()
        ask = self._asks.get(key)
        if ask is None or (ask.task.done() and now - ask.at >= ON_DEMAND_WAIT_SECONDS):
            ask = self._asks[key] = _Ask(now, asyncio.create_task(self._on_demand.request(connector_id, country)))
            ask.task.add_done_callback(partial(self._asked, key))
        return ask.task

    def _asked(self, key: tuple[str, str], task: asyncio.Task[None]) -> None:
        """An ask is done: one that failed is logged and forgotten, so the next miss asks again at once."""
        error = None if task.cancelled() else task.exception()
        if error is None and not task.cancelled():
            return
        held = self._asks.get(key)
        if held is not None and held.task is task:
            del self._asks[key]
        if error is not None:
            logger.warning(
                "Country slot group could not be requested",
                connector_id=key[0],
                country=key[1],
                error=error_text(error),
            )

    # --- Sticky quarantine, strategies, rendering -------------------------------------------

    async def _is_sticky_quarantine_blocked(self, project_id: str, session_id: str | None) -> bool:
        """Whether the session is held to its quarantined proxy instead of moving to another: projects with ``sticky_quarantine``.

        The project's strategy says which proxy it holds the session to (only sticky holds any, wherever the binding was
        made); a retired slot holds no session.
        """
        if session_id is None:
            return False
        strategy = self.strategy_for_project(project_id)
        if not any(
            view.rate_limit is not None and view.rate_limit.sticky_quarantine
            for view in self._snapshot.connector_views(project_id)
        ):
            return False
        bound = await strategy.held_proxy(session_id, redis_client=self._redis, project_id=project_id)
        snapshot = self._snapshot
        proxy = snapshot.proxy(bound) if bound else None
        view = snapshot.connector_view(proxy.connector_id) if proxy is not None else None
        return not (
            proxy is None
            or view is None
            or proxy.status != ProxyStatus.HEALTHY
            or self._exclusions.is_retired(proxy.id)
            or not self._is_quarantined(snapshot, proxy.id)
            or view.rate_limit is None
            or not view.rate_limit.sticky_quarantine
        )

    async def _sticky_avoid_hold(
        self, snapshot: RoutingSnapshot, project_id: str, session_id: str | None, reputation: RequestReputation
    ) -> Proxy | None:
        """The proxy the session is held to while it is avoided for the request's site, instead of moving to another:
        projects that do not move refused sessions (``location_session_move`` off); None when the session is not held.

        As for ``sticky_quarantine``, only a session the project's strategy holds (sticky's) is held, and a row that is
        unhealthy or retired holds none. A held session stays in use, as a request through its proxy would keep it, so
        it is refused until the avoid ends rather than placed again once its binding goes idle.
        """
        if session_id is None or not reputation.avoided:
            return None
        project = snapshot.project(project_id)
        if project is None or project.location_session_move:
            return None
        strategy = self.strategy_for_project(project_id)
        bound = await strategy.held_proxy(session_id, redis_client=self._redis, project_id=project_id)
        if bound is None or bound not in reputation.avoided:
            return None
        proxy = snapshot.proxy(bound)
        if proxy is None or proxy.status != ProxyStatus.HEALTHY or self._exclusions.is_retired(bound):
            return None
        strategy.hold(session_id, bound, redis_client=self._redis, project_id=project_id)
        return proxy

    async def _held_without_udp(
        self, snapshot: RoutingSnapshot, project_id: str, session_id: str | None
    ) -> ConnectorView | None:
        """The connector of the row the project's strategy holds the session to, when that connector takes no UDP.

        A UDP request then fails, and the binding stays as it is: moving the session to a connector that takes UDP would
        move its TCP exit too. As for the other holds, a row that is unhealthy or retired holds none.
        """
        if session_id is None:
            return None
        strategy = self.strategy_for_project(project_id)
        bound = await strategy.held_proxy(session_id, redis_client=self._redis, project_id=project_id)
        proxy = snapshot.proxy(bound) if bound else None
        if proxy is None or proxy.status != ProxyStatus.HEALTHY or self._exclusions.is_retired(proxy.id):
            return None
        view = snapshot.connector_view(proxy.connector_id)
        return view if view is not None and not view.takes_udp else None

    def udp_endpoint(self, proxy: Proxy) -> UdpEndpoint:
        """Where the UDP association through ``proxy``, as selected (rendered on a dynamic gateway), goes to the vendor.

        Raises:
            ValueError: the connector takes no UDP now, or the vendor username would pass the 255 bytes SOCKS5 takes.
        """
        view = self._snapshot.connector_view(proxy.connector_id)
        udp = view.udp if view is not None and view.takes_udp else None
        if udp is None:
            raise ValueError(f"The connector of proxy {proxy.id} takes no UDP")
        return UdpEndpoint(proxy.host, udp.port, udp.vendor_username(proxy.username or ""), proxy.password or "")

    def render_session(
        self, proxy: Proxy, project_id: str, session_id: str, location: LocationTarget | None, generation: int
    ) -> Proxy:
        """The dynamic gateway row ``proxy`` was selected from, rendered for the client session at ``generation``.

        What preflight forwards through once it moved the session off a refused exit; ``proxy`` itself when the feed no
        longer holds the row.
        """
        snapshot = self._snapshot
        row = snapshot.proxy(proxy.id)
        if row is None:
            return proxy
        return self._render(snapshot, row, project_id, session_id, location or None, generation)

    @staticmethod
    def _render(
        snapshot: RoutingSnapshot,
        proxy: Proxy,
        project_id: str,
        session_id: str | None,
        location: LocationTarget | None,
        generation: int = 0,
    ) -> Proxy:
        """The gateway row as one request uses it: the vendor session and place rendered, credentials filled."""
        view = snapshot.connector_view(proxy.connector_id)
        provider = view.provider if view is not None else None
        if view is None or provider is None or not provider.is_dynamic:
            # The row says dynamic but its connector no longer does (mid-sync): use it as the feed has it.
            return proxy
        rendered = provider.render_request(
            proxy, sessid=session_id, location=location, scope=project_id, untargeted=view.untargeted_countries or None,
            generation=generation,
        )
        # Rendering puts the secrets back as placeholders; the section's credential fills them.
        return resolve_credentials(rendered, view.credential, view.connector)

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Provisioning strategies: how a connector's desired slots become proxies.

Each strategy implements the same ``sync`` / ``refresh`` contract the provider
syncer drives. :class:`ProxyBuilder` is shared by all of them and is the only
place a :class:`~api.models.proxy.Proxy` row is assembled from a descriptor.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Iterable
from typing import Any, Literal
from uuid import UUID, uuid5

import structlog

from api.geo.models import (
    META_COUNTRY,
    META_DISCOVERED_IP,
    META_DYNAMIC_SESSIONS,
    META_ENDPOINT_CITY,
    META_ENDPOINT_COUNTRY,
    META_ENDPOINT_STATE,
    META_GEO_COUNTRY,
    META_VENDOR_CITY,
    META_VENDOR_COUNTRY,
    META_VENDOR_STATE,
)
from api.models.location import LocationTarget
from api.models.proxy import Proxy, ProxyStatus, proxy_url
from api.providers.base import _sort_proxies_healthy_first
from api.providers.sdk.descriptor import (
    MAX_SOCKS_USERNAME_BYTES,
    ProviderDescriptor,
    ProxyTypeSpec,
    UdpRelay,
    check_port_range,
)
from api.providers.sdk.session_ids import SessionIdGenerator
from api.providers.sdk.sources import IpDiscoverer, KnownIpsSource, ListedProxy, ListSource
from api.providers.sdk.templating import (
    RenderContext,
    TemplateRenderer,
    resolve_runtime_placeholders,
)

logger = structlog.get_logger()

SyncResult = tuple[list[Proxy], list[str]]

META_SESSION_ID = "session_id"
META_PROXY_TYPE = "proxy_type"
META_HASHED_IP = "hashed_ip"


# Where a source's word about an exit's place is kept, per level: the vendor's
# (its list, known-IP API or own discovery endpoint) and an independent endpoint's.
_VENDOR_PLACE_KEYS = (META_VENDOR_COUNTRY, META_VENDOR_STATE, META_VENDOR_CITY)
_ENDPOINT_PLACE_KEYS = (META_ENDPOINT_COUNTRY, META_ENDPOINT_STATE, META_ENDPOINT_CITY)


def record_place_claim(metadata: dict[str, Any], place: LocationTarget, *, vendor: bool) -> None:
    """Write what a source said about an exit's place, replacing what that source said before.

    ``vendor`` says the place is the vendor's claim rather than a third-party
    endpoint's observation; attribution treats the two differently, so each
    has its own keys and the other's are cleared. The country also lands in
    ``country`` for routing until attribution resolves it.
    """
    own, other = (_VENDOR_PLACE_KEYS, _ENDPOINT_PLACE_KEYS) if vendor else (_ENDPOINT_PLACE_KEYS, _VENDOR_PLACE_KEYS)
    for key, value in zip(own, (place.country, place.state, place.city), strict=True):
        if value:
            metadata[key] = value
        else:
            metadata.pop(key, None)
    for key in other:
        metadata.pop(key, None)
    if place.country:
        metadata[META_COUNTRY] = place.country


def recorded_place_claim(metadata: dict[str, Any], *, vendor: bool) -> LocationTarget | None:
    """The place a source last said, as :func:`record_place_claim` stored it."""
    keys = _VENDOR_PLACE_KEYS if vendor else _ENDPOINT_PLACE_KEYS
    values = [metadata.get(key) for key in keys]
    return LocationTarget(*[v if isinstance(v, str) and v else None for v in values]) or None
# On a request rendered for a dynamic gateway: the connector's percentage of
# session-less requests preflight may echo to observe the exit.
META_EXIT_SAMPLE_PERCENT = "exit_sample_percent"
# On a request rendered for a client session: how long the vendor keeps the
# session's exit, in seconds, when the connector sets it.
META_SESSION_SECONDS = "session_seconds"
META_LIST_IDENTITY = "list_identity"
META_PROVIDER = "provider"
# The metadata keys and the tags a row's proxy type last rendered on it, so a later edit of the type can take back
# what it no longer renders.
META_TYPE_KEYS = "type_keys"
META_TYPE_TAGS = "type_tags"

# Namespace of the proxy IDs derived from what a row stands for (ProxyBuilder.stable_id).
_STABLE_PROXY_IDS = UUID("40469fb7-f914-4101-abe6-ebacafcae08c")
# The fields of a gateway-style row its proxy type renders (ProxyBuilder.refit).
_RENDERED_FIELDS = ("host", "port", "protocol", "username", "password")


class ProxyBuilder:
    """Assembles proxy rows for one proxy type from render contexts."""

    def __init__(
        self,
        descriptor: ProviderDescriptor,
        ptype: ProxyTypeSpec,
        connector_id: str,
        renderer: TemplateRenderer | None = None,
    ) -> None:
        self._descriptor = descriptor
        self._ptype = ptype
        self._connector_id = connector_id
        self._renderer = renderer or TemplateRenderer()

    @property
    def ptype(self) -> ProxyTypeSpec:
        return self._ptype

    def port(self, ctx: RenderContext) -> int:
        """Gateway port for ``ctx``: the literal port, or the rendered port template."""
        spec = self._ptype.port
        if spec is None:
            return 0
        if isinstance(spec, int):
            return spec
        text = self._renderer.render_string(spec, ctx).strip()
        try:
            number = int(text)
        except ValueError as exc:
            raise ValueError(
                f"proxy type '{self._ptype.key}': port template '{spec}' rendered to '{text}', not a number"
            ) from exc
        return check_port_range(number)

    def udp_relay(self, ctx: RenderContext) -> UdpRelay | None:
        """The type's UDP relay with its port and suffix rendered for ``ctx``; None when the type declares none.

        Raises:
            ValueError: the port renders to no port from 1 to 65535, or the suffix to more than a SOCKS5 username holds.
        """
        udp = self._ptype.udp
        if udp is None:
            return None
        port = udp.port if isinstance(udp.port, int) else self._renderer.render_string(udp.port, ctx).strip()
        try:
            number = check_port_range(int(port))
        except ValueError:
            raise ValueError(f"the UDP port renders to '{port}', not a port from 1 to 65535") from None
        suffix = self._renderer.render_string(udp.username_suffix, ctx).strip() if udp.username_suffix else ""
        if len(suffix.encode()) > MAX_SOCKS_USERNAME_BYTES:
            raise ValueError(
                f"the UDP username suffix renders to more than the {MAX_SOCKS_USERNAME_BYTES} bytes "
                "a SOCKS5 username holds"
            )
        return UdpRelay(port=number, username_suffix=suffix or None)

    def stable_id(self, key: str) -> str:
        """The ID of the connector's row for ``key`` (what the row stands for), the same in every sync.

        Two syncs that race build the same rows, and the insert skips an ID that is stored, so one row lands. Only for
        what comes back as itself: a fresh vendor session keeps a random ID, or it would take over the quarantine,
        health and verdicts of the session it replaces.
        """
        return str(uuid5(_STABLE_PROXY_IDS, f"{self._connector_id}/{key}"))

    def build(self, ctx: RenderContext, *, port: int | None = None, status: ProxyStatus) -> Proxy:
        """Create a proxy for a gateway-style (session/port) type, with the record of the metadata keys its templates
        rendered and the tags it added, which :meth:`refit` takes back once the type no longer has them."""
        host = self._renderer.render(self._ptype.host, ctx, "proxy")
        metadata = self.metadata(ctx)
        # A template that renders empty puts no key on the row.
        metadata[META_TYPE_KEYS] = sorted(key for key in self._ptype.metadata if key in metadata)
        metadata[META_TYPE_TAGS] = sorted(set(self._ptype.tags))
        proxy = Proxy(
            host=host,
            port=port if port is not None else self.port(ctx),
            protocol=self._ptype.protocol,
            username=self._renderer.render(self._ptype.username, ctx, "proxy") or None,
            password=self._renderer.render(self._ptype.password, ctx, "proxy") or None,
            connector_id=self._connector_id,
            status=status,
            tags=list(self._ptype.tags),
            metadata=metadata,
        )
        return proxy

    def build_listed(self, listed: ListedProxy, ctx: RenderContext) -> Proxy:
        """Create a proxy for a list-mode entry (credentials come from the vendor), its ID derived from the entry."""
        username = listed.username
        password = listed.password
        if self._ptype.username is not None:
            username = (
                self._renderer.render(self._ptype.username, ctx.with_item(listed.raw), "proxy")
                or None
            )
        if self._ptype.password is not None:
            password = (
                self._renderer.render(self._ptype.password, ctx.with_item(listed.raw), "proxy")
                or None
            )
        metadata = self.metadata(ctx.with_item(listed.raw))
        metadata[META_LIST_IDENTITY] = listed.identity
        if listed.place:
            record_place_claim(metadata, listed.place, vendor=True)
        return Proxy(
            id=self.stable_id(f"list/{ctx.target_country or ''}/{listed.identity}"),
            host=listed.host,
            port=listed.port,
            protocol=listed.protocol,
            username=username,
            password=password,
            connector_id=self._connector_id,
            status=ProxyStatus.HEALTHY,
            tags=list(self._ptype.tags),
            metadata=metadata,
        )

    def rerender(self, proxy: Proxy, ctx: RenderContext) -> None:
        """Re-render username/password after per-slot variables (e.g. discovered IP) changed."""
        proxy.username = self._renderer.render(self._ptype.username, ctx, "proxy") or None
        proxy.password = self._renderer.render(self._ptype.password, ctx, "proxy") or None

    def rerender_endpoint(self, proxy: Proxy, ctx: RenderContext) -> None:
        """Re-render host and port, and take the type's protocol, for a session type whose gateway follows the request.

        Not for port mode: there the slot's port is ``base + index``, which the
        port template alone does not know.
        """
        proxy.host = self._renderer.render(self._ptype.host, ctx, "proxy")
        proxy.port = self.port(ctx)
        proxy.protocol = self._ptype.protocol

    def refit(self, proxy: Proxy, ctx: RenderContext, *, port: int | None = None) -> bool:
        """Bring a stored row to the type as it reads now, rendered for the slot ``ctx`` names (``port`` keeping a slot's
        own port); whether it changed.

        Of the tags and metadata only what a type put on the row is rewritten: this type's, and what the row's record
        says (on a row from before the record, the type the row names, or this type when it names none the descriptor
        has), so tags set by hand and the session, exit and place stay. The record is brought up to date too.
        """
        fresh = self.build(ctx, port=port, status=proxy.status)
        changed = False
        for name in _RENDERED_FIELDS:
            value = getattr(fresh, name)
            if getattr(proxy, name) != value:
                setattr(proxy, name, value)
                changed = True
        former = self._descriptor.get_proxy_type(str(proxy.metadata.get(META_PROXY_TYPE, ""))) or self._ptype
        added = self._recorded(proxy, META_TYPE_TAGS, former.tags)
        # A tag of the type that the row held before the type had it was set by hand, and stays the row's own.
        record = {
            META_TYPE_KEYS: fresh.metadata[META_TYPE_KEYS],
            META_TYPE_TAGS: sorted({tag for tag in self._ptype.tags if tag in added or tag not in proxy.tags}),
        }
        kept = [tag for tag in proxy.tags if tag not in added or tag in self._ptype.tags]
        tags = [*kept, *(tag for tag in self._ptype.tags if tag not in kept)]
        if tags != proxy.tags:
            proxy.tags = tags
            changed = True
        rendered = self._recorded(proxy, META_TYPE_KEYS, former.metadata)
        for key in {META_PROVIDER, META_PROXY_TYPE, *self._ptype.metadata, *rendered}:
            value = fresh.metadata.get(key)
            if value is None:
                changed |= proxy.metadata.pop(key, None) is not None
            elif proxy.metadata.get(key) != value:
                proxy.metadata[key] = value
                changed = True
        for key, value in record.items():
            if proxy.metadata.get(key) != value:
                proxy.metadata[key] = value
                changed = True
        return changed

    def metadata(self, ctx: RenderContext) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            META_PROVIDER: self._descriptor.id,
            META_PROXY_TYPE: self._ptype.key,
        }
        for key, template in self._ptype.metadata.items():
            value = self._renderer.render_string(template, ctx, "full")
            if value != "":
                metadata[key] = value
        if ctx.session_id is not None:
            metadata[META_SESSION_ID] = ctx.session_id
        if ctx.target_country:
            metadata[META_GEO_COUNTRY] = ctx.target_country
        return metadata

    @staticmethod
    def _recorded(proxy: Proxy, key: str, fallback: Iterable[str]) -> set[str]:
        """The names a row's record under ``key`` holds; ``fallback`` on a row from before the record."""
        record = proxy.metadata.get(key)
        return set(fallback if record is None else record)

    def slot_count(self, ctx: RenderContext) -> int:
        """Desired number of slots from the type's ``count_field`` (default 1)."""
        raw = ctx.lookup(self._ptype.count_field)
        if raw is None or raw == "":
            return 1
        try:
            return max(0, int(float(raw)))
        except (TypeError, ValueError):
            return 1

    def resolved_url(self, proxy: Proxy, ctx: RenderContext) -> str:
        """Proxy URL with runtime placeholders resolved, for discovery requests."""
        values: dict[str, Any] = {**ctx.credential, **ctx.connector}
        username = resolve_runtime_placeholders(proxy.username, values)
        password = resolve_runtime_placeholders(proxy.password, values)
        return proxy_url(proxy.protocol, proxy.host, proxy.port, username, password)


class SyncStrategy(ABC):
    """Contract the provider syncer drives (see ``SyncableProvider``)."""

    def needs_periodic_sync(self) -> bool:
        """Whether the periodic refresh should also reconcile additions."""
        return False

    @abstractmethod
    async def sync(self, existing: list[Proxy]) -> SyncResult:
        """Return ``(proxies_to_add, proxy_ids_to_remove)``."""

    @abstractmethod
    async def refresh(self, proxies: list[Proxy]) -> SyncResult:
        """Return ``(changed_proxies, proxy_ids_to_remove)``, changing the stored rows in place.

        Only proxies whose definition actually changed are returned, so the
        syncer writes and announces nothing for a stable pool.
        """


class SessionStrategy(SyncStrategy):
    """A gateway type whose rows differ only by vendor session: a refresh re-renders them, with no vendor round trip."""

    def __init__(
        self, builder: ProxyBuilder, ctx: RenderContext, session_ids: SessionIdGenerator
    ) -> None:
        self._builder = builder
        self._ctx = ctx
        self._session_ids = session_ids

    async def refresh(self, proxies: list[Proxy]) -> SyncResult:
        """Re-render each row from the current settings under its own session id; the rows that changed."""
        changed = [
            proxy
            for proxy in proxies
            if self._builder.refit(proxy, self._ctx.with_slot(session_id=proxy.metadata.get(META_SESSION_ID)))
        ]
        return changed, []


class SessionModeStrategy(SessionStrategy):
    """Gateway + a fresh session id per slot; the vendor rotates the exit IP."""

    async def sync(self, existing: list[Proxy]) -> SyncResult:
        target = self._builder.slot_count(self._ctx)
        current = len(existing)
        if current < target:
            to_add = [
                self._builder.build(
                    self._ctx.with_slot(session_id=self._session_ids.generate(), index=index),
                    status=ProxyStatus.HEALTHY,
                )
                for index in range(current, target)
            ]
            return to_add, []
        if current > target:
            ordered = _sort_proxies_healthy_first(existing)
            return [], [p.id for p in ordered[target:]]
        return [], []


class DynamicSessionStrategy(SessionStrategy):
    """One gateway row; the session id and country are rendered per request.

    The row exists so routing, metrics and rate limiting keep a proxy to
    attach to. It is never health-checked (no single exit speaks for a
    rotating pool) and is always healthy. Its stored credentials carry a
    random session id only so the row is a complete, valid proxy for the
    Detect button and the provider test; ``DescriptorProvider.render_request``
    replaces them for client traffic. Nothing about the row depends on a
    country, so the connector's country list is an allow-list applied at
    routing.
    """

    def build_gateway(self) -> Proxy:
        """The connector's gateway row, the same ID each time: its verdicts are per client session, which outlive it."""
        proxy = self._builder.build(
            self._ctx.with_slot(session_id=self._session_ids.generate()),
            status=ProxyStatus.HEALTHY,
        )
        proxy.id = self._builder.stable_id("gateway")
        proxy.metadata[META_DYNAMIC_SESSIONS] = "true"
        return proxy

    async def sync(self, existing: list[Proxy]) -> SyncResult:
        gateways = [p for p in existing if p.is_dynamic_gateway]
        if gateways:
            keep = _sort_proxies_healthy_first(gateways)[0]
            return [], [p.id for p in existing if p.id != keep.id]
        # Switching a pool connector to dynamic: every slot row goes, one gateway row arrives.
        return [self.build_gateway()], [p.id for p in existing]


class PortModeStrategy(SyncStrategy):
    """One exit IP per slot, reached through a gateway port or a pinned-IP username.

    ``sequential``: slot *i* is ``base_port + i`` and the IP behind it is
    discovered through the proxy. ``fixed``: every slot uses the same port and
    the IP is pinned via ``{discovered_ip}`` in the username, sourced from the
    vendor's known-IP API when configured and discovered otherwise.

    With ``countries`` set (a connector that lists countries the credentials
    cannot geo-target with, e.g. Oxylabs ISP), the slot count applies per
    country: ports are scanned (or known IPs picked) and only IPs located in
    one of the wanted countries are kept, until every country has its count
    or discovery starts returning failures or IPs already held.
    """

    def __init__(
        self,
        builder: ProxyBuilder,
        ctx: RenderContext,
        discoverer: IpDiscoverer,
        known_ips: KnownIpsSource | None = None,
        countries: list[str] | None = None,
    ) -> None:
        self._builder = builder
        self._ctx = ctx
        self._discoverer = discoverer
        self._known_ips = known_ips
        self._spec = builder.ptype
        self._base_port = builder.port(ctx)
        self._countries: list[str] = [
            c.strip().upper() for c in (countries or []) if c and c.strip()
        ]

    @property
    def _sequential(self) -> bool:
        return self._spec.port_strategy == "sequential"

    @property
    def _discovery_is_claim(self) -> bool:
        """A vendor-operated discovery URL speaks for the vendor; a third-party echo is evidence."""
        discovery = self._spec.discovery
        return discovery is None or discovery.vendor_operated

    # --- sync -----------------------------------------------------------------

    async def sync(self, existing: list[Proxy]) -> SyncResult:
        target = self._builder.slot_count(self._ctx)
        if self._countries:
            to_add, to_remove = await self._sync_by_country(existing, target)
        elif self._sequential:
            to_add, to_remove = await self._sync_sequential(existing, target)
        else:
            to_add, to_remove = await self._sync_fixed(existing, target)
        # A refresh that re-pins a fixed row keeps its ID, derived from its first IP: a new row of that IP takes the
        # next ID of its key no row holds, which two syncs reading the same rows pick alike.
        held = {proxy.id for proxy in existing}
        for proxy in to_add:
            key = self._row_key(proxy)
            stable = self._builder.stable_id(key)
            number = 1
            while stable in held:
                number += 1
                stable = self._builder.stable_id(f"{key}/{number}")
            proxy.id = stable
        return to_add, to_remove

    def _row_key(self, proxy: Proxy) -> str:
        """What a new row stands for: its gateway port (sequential), or the exit IP its username pins (fixed)."""
        group = self._ctx.target_country or ""
        if self._sequential:
            return f"port/{group}/{proxy.port}"
        return f"ip/{group}/{proxy.metadata[META_DISCOVERED_IP]}"

    # --- country-filtered sync ------------------------------------------------------

    @staticmethod
    def _proxy_country(proxy: Proxy) -> str | None:
        value = proxy.metadata.get(META_COUNTRY)
        return value.strip().upper() if isinstance(value, str) and value.strip() else None

    @property
    def _allowed_countries(self) -> set[str] | None:
        """Countries a proxy of this strategy may exit from, or None when unconstrained.

        Either the discovery filter (types that cannot geo-target their
        credentials) or, for a per-country slot group, the group's country.
        """
        if self._countries:
            return set(self._countries)
        if self._ctx.target_country:
            return {self._ctx.target_country.strip().upper()}
        return None

    def needs_periodic_sync(self) -> bool:
        # With a country constraint, refresh may drop proxies that moved
        # elsewhere; the reconciliation right after it discovers replacements.
        return self._allowed_countries is not None

    def _moved_out(self, proxy: Proxy, place: LocationTarget | None) -> bool:
        """True when a refreshed location falls outside the allowed countries."""
        allowed = self._allowed_countries
        code = place.country if place and place.country else ""
        if allowed is None or not code or code in allowed:
            return False
        logger.info(
            "Proxy exit location moved outside the configured countries, removing",
            proxy_id=proxy.id,
            ip=proxy.metadata.get(META_DISCOVERED_IP),
            country=code,
            allowed=sorted(allowed),
        )
        return True

    async def _sync_by_country(self, existing: list[Proxy], per_country: int) -> SyncResult:
        """Keep ``per_country`` proxies for each wanted country; discover the rest."""
        wanted: dict[str, int] = dict.fromkeys(self._countries, per_country)
        keep: list[Proxy] = []
        to_remove: list[str] = []
        for proxy in _sort_proxies_healthy_first(existing):
            country = self._proxy_country(proxy)
            if country is not None and wanted.get(country, 0) > 0:
                wanted[country] -= 1
                keep.append(proxy)
            else:
                # Located outside the wanted countries (or surplus): let it go.
                to_remove.append(proxy.id)
        if not any(wanted.values()):
            return [], to_remove
        existing_ips = self._existing_ips(keep)
        if self._sequential:
            to_add = await self._scan_ports_for_countries(
                {p.port for p in keep}, existing_ips, wanted
            )
        else:
            to_add = await self._fill_fixed_for_countries(len(keep), existing_ips, wanted)
        return to_add, to_remove

    async def _scan_ports_for_countries(
        self, used_ports: set[int], existing_ips: set[str], wanted: dict[str, int]
    ) -> list[Proxy]:
        """Walk the gateway ports upwards, keeping only IPs in wanted countries.

        Stops when every country has its count, after the configured run of
        failures or duplicate IPs (the account's allocation is exhausted), or
        at ``max_scan_ports``.
        """
        discovery = self._spec.discovery
        assert discovery is not None
        proxies: list[Proxy] = []
        consecutive_failures = 0
        consecutive_duplicates = 0
        scanned = 0
        port = self._base_port
        while any(wanted.values()) and scanned < discovery.max_scan_ports:
            if port in used_ports:
                port += 1
                continue
            scanned += 1
            index = port - self._base_port
            proxy = self._build_slot(index, port, ProxyStatus.INITIALIZING)
            ip, place = await self._discover(proxy, index, port)
            port += 1
            if ip is None:
                consecutive_failures += 1
                if consecutive_failures >= discovery.max_consecutive_failures:
                    logger.warning(
                        "Too many consecutive failed ports, stopping country scan",
                        port=port - 1,
                        wanted=wanted,
                    )
                    break
                continue
            consecutive_failures = 0
            if ip in existing_ips:
                consecutive_duplicates += 1
                if consecutive_duplicates >= discovery.max_consecutive_duplicates:
                    logger.warning(
                        "Ports keep returning IPs already held, stopping country scan",
                        port=port - 1,
                        wanted=wanted,
                    )
                    break
                continue
            consecutive_duplicates = 0
            code = place.country if place and place.country else ""
            if not code or wanted.get(code, 0) <= 0:
                logger.debug(
                    "Skipping port outside wanted countries",
                    port=port - 1,
                    ip=ip,
                    country=code or None,
                )
                continue
            existing_ips.add(ip)
            self._assign_ip(proxy, index, port - 1, ip, place, vendor=self._discovery_is_claim)
            wanted[code] -= 1
            proxies.append(proxy)
        if any(wanted.values()):
            logger.warning("Country scan ended short of target", remaining=wanted, scanned=scanned)
        return proxies

    async def _fill_fixed_for_countries(
        self, start_index: int, existing_ips: set[str], wanted: dict[str, int]
    ) -> list[Proxy]:
        """Fixed-port strategy: pick wanted-country IPs from the vendor list, else retry discovery."""
        discovery = self._spec.discovery
        assert discovery is not None
        proxies: list[Proxy] = []
        index = start_index
        if self._known_ips is not None:
            known = await self._known_ips.fetch(self._ctx)
            if known:
                for entry in known:
                    code = entry.place.country if entry.place and entry.place.country else ""
                    if entry.ip in existing_ips or wanted.get(code, 0) <= 0:
                        continue
                    proxy = self._build_slot(index, self._base_port, ProxyStatus.INITIALIZING)
                    self._assign_ip(proxy, index, self._base_port, entry.ip, entry.place, vendor=True)
                    existing_ips.add(entry.ip)
                    wanted[code] -= 1
                    proxies.append(proxy)
                    index += 1
                if any(wanted.values()):
                    logger.warning(
                        "Vendor IP list does not cover the wanted countries", remaining=wanted
                    )
                return proxies
            logger.warning("Known-IP API unavailable, falling back to per-slot discovery")
        consecutive_failures = 0
        attempts_left = discovery.max_scan_ports
        while any(wanted.values()) and attempts_left > 0:
            attempts_left -= 1
            proxy = self._build_slot(index, self._base_port, ProxyStatus.INITIALIZING)
            ip, place = await self._discover(proxy, index, self._base_port)
            if ip is None:
                consecutive_failures += 1
                if consecutive_failures >= discovery.max_consecutive_failures:
                    break
                continue
            consecutive_failures = 0
            code = place.country if place and place.country else ""
            if ip in existing_ips or not code or wanted.get(code, 0) <= 0:
                continue
            existing_ips.add(ip)
            self._assign_ip(
                proxy, index, self._base_port, ip, place, vendor=self._discovery_is_claim
            )
            wanted[code] -= 1
            proxies.append(proxy)
            index += 1
        return proxies

    async def _sync_sequential(self, existing: list[Proxy], target: int) -> SyncResult:
        target_ports = set(range(self._base_port, self._base_port + target))
        existing_ports = {p.port for p in existing}
        to_remove = [p.id for p in existing if p.port not in target_ports]
        missing_ports = sorted(target_ports - existing_ports)
        existing_ips = self._existing_ips(existing)
        slots = [(port - self._base_port, port) for port in missing_ports]
        to_add = await self._fill_slots(slots, existing_ips)
        return to_add, to_remove

    async def _sync_fixed(self, existing: list[Proxy], target: int) -> SyncResult:
        current = len(existing)
        if current > target:
            ordered = _sort_proxies_healthy_first(existing)
            return [], [p.id for p in ordered[target:]]
        slots = [(index, self._base_port) for index in range(current, target)]
        to_add = await self._fill_slots(slots, self._existing_ips(existing))
        return to_add, []

    async def _fill_slots(
        self, slots: list[tuple[int, int]], existing_ips: set[str]
    ) -> list[Proxy]:
        if not slots:
            return []
        if self._known_ips is not None:
            from_api = await self._fill_from_known_ips(slots, existing_ips)
            if from_api is not None:
                return from_api
            logger.warning("Known-IP API unavailable, falling back to per-slot discovery")
        return await self._fill_by_discovery(slots, existing_ips)

    async def _fill_from_known_ips(
        self, slots: list[tuple[int, int]], existing_ips: set[str]
    ) -> list[Proxy] | None:
        assert self._known_ips is not None
        known = await self._known_ips.fetch(self._ctx)
        if not known:
            return None
        # One entry per IP: an IP listed twice would pin two slots to one exit, under one ID.
        available = list({entry.ip: entry for entry in known if entry.ip not in existing_ips}.values())
        if len(available) < len(slots):
            logger.warning(
                "Not enough IPs available from provider",
                needed=len(slots),
                available=len(available),
            )
        proxies: list[Proxy] = []
        for (index, port), entry in zip(slots, available, strict=False):
            proxy = self._build_slot(index, port, ProxyStatus.INITIALIZING)
            self._assign_ip(proxy, index, port, entry.ip, entry.place, vendor=True)
            existing_ips.add(entry.ip)
            proxies.append(proxy)
        return proxies

    async def _fill_by_discovery(
        self, slots: list[tuple[int, int]], existing_ips: set[str]
    ) -> list[Proxy]:
        discovery = self._spec.discovery
        assert discovery is not None
        proxies: list[Proxy] = []
        consecutive_failures = 0
        consecutive_duplicates = 0
        for index, port in slots:
            proxy = self._build_slot(index, port, ProxyStatus.INITIALIZING)
            outcome = await self._discover_slot(proxy, index, port, existing_ips)
            if outcome == "added":
                proxies.append(proxy)
                consecutive_failures = 0
                consecutive_duplicates = 0
                continue
            if outcome == "duplicate":
                # A fixed gateway port always maps to the same exit IP, so skip
                # the port and move on; give up once the vendor keeps handing
                # back IPs we already hold.
                consecutive_duplicates += 1
                if consecutive_duplicates >= discovery.max_consecutive_duplicates:
                    logger.warning(
                        "Too many consecutive duplicate IPs, stopping discovery",
                        index=index,
                        port=port,
                    )
                    break
                continue
            consecutive_failures += 1
            if consecutive_failures >= discovery.max_consecutive_failures:
                logger.warning(
                    "Too many consecutive failed slots, stopping discovery", index=index, port=port
                )
                break
        return proxies

    async def _discover_slot(
        self, proxy: Proxy, index: int, port: int, existing_ips: set[str]
    ) -> Literal["added", "duplicate", "failed"]:
        """Discover one slot's IP, retrying duplicates only where a retry can change the answer."""
        discovery = self._spec.discovery
        assert discovery is not None
        attempts = 1 if self._sequential else discovery.max_retries_per_slot
        saw_duplicate = False
        for attempt in range(attempts):
            ip, place = await self._discover(proxy, index, port)
            if ip is None:
                return "failed"
            if ip in existing_ips:
                saw_duplicate = True
                logger.warning(
                    "Duplicate IP discovered", index=index, port=port, ip=ip, attempt=attempt + 1
                )
                continue
            existing_ips.add(ip)
            self._assign_ip(proxy, index, port, ip, place, vendor=self._discovery_is_claim)
            return "added"
        return "duplicate" if saw_duplicate else "failed"

    # --- refresh -------------------------------------------------------------

    async def refresh(self, proxies: list[Proxy]) -> SyncResult:
        """Re-render each slot from the current settings, then check its exit; the rows that changed, in their order."""
        if not proxies:
            return [], []
        # Re-rendered first, so discovery asks through each slot as the type now reads.
        refitted = [proxy for proxy in proxies if self._refit(proxy)]
        moved, to_remove = await self._refresh_exits(proxies)
        changed = {proxy.id for proxy in [*refitted, *moved]} - set(to_remove)
        return [proxy for proxy in proxies if proxy.id in changed], to_remove

    def _refit(self, proxy: Proxy) -> bool:
        """Re-render a slot as :meth:`_build_slot` builds it: on its own port when sequential, else on the type's port
        with the exit IP its username pins."""
        if self._sequential:
            port, ip = proxy.port, None
        else:
            port, ip = self._base_port, proxy.metadata.get(META_DISCOVERED_IP)
        ctx = self._ctx.with_slot(index=self._slot_index(proxy), port=port, discovered_ip=ip)
        return self._builder.refit(proxy, ctx, port=port)

    async def _refresh_exits(self, proxies: list[Proxy]) -> SyncResult:
        """Ask the vendor where each slot exits now: the rows whose exit or place moved, and the rows to remove."""
        if self._known_ips is not None:
            via_api = await self._refresh_from_known_ips(proxies)
            if via_api is not None:
                return via_api
            logger.warning("Known-IP API unavailable for refresh, falling back to discovery")
        return await self._refresh_by_discovery(proxies)

    async def _refresh_from_known_ips(self, proxies: list[Proxy]) -> SyncResult | None:
        assert self._known_ips is not None
        known = await self._known_ips.fetch(self._ctx)
        if not known:
            return None
        by_ip = {entry.ip: entry.place for entry in known}
        updated: list[Proxy] = []
        to_remove: list[str] = []
        seen: set[str] = set()
        for proxy in proxies:
            ip = proxy.metadata.get(META_DISCOVERED_IP)
            if not ip or ip not in by_ip:
                logger.info(
                    "Proxy IP no longer offered by provider, removing", proxy_id=proxy.id, ip=ip
                )
                to_remove.append(proxy.id)
                continue
            if ip in seen:
                to_remove.append(proxy.id)
                continue
            seen.add(ip)
            place = by_ip[ip]
            if self._moved_out(proxy, place):
                to_remove.append(proxy.id)
                continue
            # Compared against the recorded claim only: META_COUNTRY is what
            # attribution resolved and may legitimately differ from the vendor.
            if place and recorded_place_claim(proxy.metadata, vendor=True) != place:
                record_place_claim(proxy.metadata, place, vendor=True)
                updated.append(proxy)  # only changed rows are written back and announced
        return updated, to_remove

    async def _refresh_by_discovery(self, proxies: list[Proxy]) -> SyncResult:
        """Re-probe every proxy's exit, a few at a time, and report only what changed.

        Probes run concurrently (``discovery.refresh_concurrency``) so a large
        connector refreshes in seconds rather than one timeout at a time;
        results are then applied in the original order so duplicate handling
        stays deterministic. Proxies whose probe failed are left as they are.
        """
        discovery = self._spec.discovery
        assert discovery is not None
        semaphore = asyncio.Semaphore(discovery.refresh_concurrency)

        async def probe(proxy: Proxy) -> tuple[int, str | None, LocationTarget | None]:
            index = self._slot_index(proxy)
            async with semaphore:
                ip, place = await self._discover(proxy, index, proxy.port)
            return index, ip, place

        results = await asyncio.gather(*(probe(p) for p in proxies))

        updated: list[Proxy] = []
        to_remove: list[str] = []
        seen: set[str] = set()
        for proxy, (index, ip, place) in zip(proxies, results, strict=True):
            if ip is None:
                continue  # probe failed; keep what we know
            if ip in seen:
                logger.warning("Duplicate IP on refresh, removing proxy", proxy_id=proxy.id, ip=ip)
                to_remove.append(proxy.id)
                continue
            seen.add(ip)
            if self._moved_out(proxy, place):
                to_remove.append(proxy.id)
                continue
            claim = self._discovery_is_claim
            if ip != proxy.metadata.get(META_DISCOVERED_IP):
                logger.info(
                    "Proxy IP changed",
                    proxy_id=proxy.id,
                    old_ip=proxy.metadata.get(META_DISCOVERED_IP),
                    new_ip=ip,
                )
                self._assign_ip(
                    proxy, index, proxy.port, ip, place or recorded_place_claim(proxy.metadata, vendor=claim), vendor=claim
                )
                updated.append(proxy)
            elif place and recorded_place_claim(proxy.metadata, vendor=claim) != place:
                # Compared against what this endpoint said last time, never
                # against META_COUNTRY: that is attribution's answer and may
                # legitimately differ. A proxy from before the keys existed is
                # written once so the claim is on record.
                record_place_claim(proxy.metadata, place, vendor=claim)
                updated.append(proxy)
            if claim:
                # Recorded as evidence before the descriptor said the URL is the
                # vendor's; relabelled. Every key goes, not just the first found.
                relabelled = [proxy.metadata.pop(key, None) is not None for key in _ENDPOINT_PLACE_KEYS]
                if any(relabelled) and proxy not in updated:
                    updated.append(proxy)
        return updated, to_remove

    # --- helpers -----------------------------------------------------------------

    def _build_slot(self, index: int, port: int, status: ProxyStatus) -> Proxy:
        return self._builder.build(
            self._ctx.with_slot(index=index, port=port), port=port, status=status
        )

    async def _discover(self, proxy: Proxy, index: int, port: int) -> tuple[str | None, LocationTarget | None]:
        url = self._builder.resolved_url(proxy, self._ctx)
        return await self._discoverer.discover_with_place(
            url, log_context={"proxy_id": proxy.id, "index": index, "port": port}
        )

    def _assign_ip(
        self, proxy: Proxy, index: int, port: int, ip: str, place: LocationTarget | None, *, vendor: bool = False
    ) -> None:
        """Record a slot's exit IP and what the source said about its place.

        ``vendor`` says the place is the vendor's claim (its list or known-IP
        API, or a discovery URL the vendor operates) rather than a third-party
        endpoint's observation; attribution treats the two differently.
        """
        proxy.display_host = ip
        proxy.metadata[META_DISCOVERED_IP] = ip
        if not self._sequential:
            proxy.metadata[META_HASHED_IP] = ip
        if place:
            record_place_claim(proxy.metadata, place, vendor=vendor)
        proxy.status = ProxyStatus.HEALTHY
        if not self._sequential:
            self._builder.rerender(
                proxy, self._ctx.with_slot(index=index, port=port, discovered_ip=ip)
            )

    def _slot_index(self, proxy: Proxy) -> int:
        if self._sequential:
            return proxy.port - self._base_port
        raw = proxy.metadata.get("index")
        try:
            return int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _existing_ips(proxies: list[Proxy]) -> set[str]:
        return {
            p.metadata[META_DISCOVERED_IP] for p in proxies if p.metadata.get(META_DISCOVERED_IP)
        }


class ListModeStrategy(SyncStrategy):
    """The vendor API returns the endpoints; we mirror the list."""

    def __init__(self, builder: ProxyBuilder, ctx: RenderContext, source: ListSource) -> None:
        self._builder = builder
        self._ctx = ctx
        self._source = source
        self._listing: list[ListedProxy] | None = None

    def needs_periodic_sync(self) -> bool:
        return True

    async def sync(self, existing: list[Proxy]) -> SyncResult:
        """Add the entries no row holds and remove the rows of entries gone from the list.

        A second row of one entry goes too, the oldest staying: syncs that raced before rows took IDs derived from
        their entries stored the list twice.
        """
        listed = await self._listed()
        wanted = {entry.identity: entry for entry in listed}
        current: dict[str, Proxy] = {}
        to_remove: list[str] = []
        for proxy in sorted(existing, key=lambda p: (p.created_at, p.id)):
            identity = self._identity(proxy)
            if identity in current:
                to_remove.append(proxy.id)
            else:
                current[identity] = proxy
        to_remove.extend(p.id for identity, p in current.items() if identity not in wanted)
        to_add = [
            self._builder.build_listed(entry, self._ctx)
            for identity, entry in wanted.items()
            if identity not in current
        ]
        return to_add, to_remove

    async def refresh(self, proxies: list[Proxy]) -> SyncResult:
        listed = await self._listed()
        wanted = {entry.identity: entry for entry in listed}
        updated: list[Proxy] = []
        to_remove: list[str] = []
        for proxy in proxies:
            entry = wanted.get(self._identity(proxy))
            if entry is None:
                to_remove.append(proxy.id)
                continue
            if self._apply_entry(proxy, entry):
                updated.append(proxy)
        return updated, to_remove

    async def _listed(self) -> list[ListedProxy]:
        """The vendor's list up to the cap, fetched once: a provider is built per sync, whose refresh and sync both read it."""
        if self._listing is None:
            self._listing = await self._source.fetch(self._ctx, limit=self._cap())
        return self._listing

    def _cap(self) -> int | None:
        """How many listed proxies to mirror (``count_field``); None mirrors the whole list."""
        raw = self._ctx.lookup(self._builder.ptype.count_field)
        if raw in (None, ""):
            return None
        try:
            cap = int(float(raw))
        except (TypeError, ValueError):
            return None
        return cap if cap > 0 else None

    def _apply_entry(self, proxy: Proxy, entry: ListedProxy) -> bool:
        fresh = self._builder.build_listed(entry, self._ctx)
        changed = (
            proxy.host != fresh.host
            or proxy.port != fresh.port
            or proxy.username != fresh.username
            or proxy.password != fresh.password
            or proxy.protocol != fresh.protocol
        )
        if changed:
            proxy.host = fresh.host
            proxy.port = fresh.port
            proxy.username = fresh.username
            proxy.password = fresh.password
            proxy.protocol = fresh.protocol
        if entry.place and recorded_place_claim(proxy.metadata, vendor=True) != entry.place:
            record_place_claim(proxy.metadata, entry.place, vendor=True)
            changed = True
        return changed

    @staticmethod
    def _identity(proxy: Proxy) -> str:
        identity = proxy.metadata.get(META_LIST_IDENTITY)
        return str(identity) if identity else f"{proxy.host}:{proxy.port}"

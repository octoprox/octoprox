# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The gateway's UDP relay for SOCKS5 UDP ASSOCIATE: QUIC datagrams between a client and its vendor's relay.

The SOCKS5 UDP header is the same on both legs, so a datagram leaves as it came, but for a site name pinned to an
address (below). Each one is a callback, never a task: a source compare, the header checks, one dict lookup, one send
and one integer add. Byte counts reach the request's meter in batches, every ``FLUSH_BYTES`` and on each
``SWEEP_SECONDS`` sweep. Datagrams go only to the vendor's relay and back to the client's address, never to the
destination a header names, so the relay cannot reach the pod network.

Each client source port counts as one QUIC connection, with an upstream socket and a vendor association of its own, all
in the association's one vendor session: the first port takes the vendor association the location check opened, unless
an HTTP/3 echo ran through it, and every other port opens its own once its first datagram is to leave, past the domain
blacklist, that datagram and the next waiting for it. So each vendor association hears from one gateway socket only:
some vendors' relays send every answer to the socket that sent to them last, others a copy to every socket that sent,
and neither can then hand a port another's answers.

A port's bytes and its one request go under the site its header names, or else the one the ClientHello in its first
datagrams asks for (:mod:`api.core.quic_sni`). A connector's domain blacklist judges each QUIC connection on its own
instead, so a client running several over one socket gets each judged by its site: a datagram whose header names a site
by that name, any other by its connection, told apart by the Destination Connection ID of its handshake packets, whose
first datagrams wait for its name. A connection the blacklist drops is refused (:mod:`api.core.quic_refusal`), so its
client falls back to TCP at once.

A site name a header carries is looked up once per association, at a public resolver, from the upstream socket of the
port that sent it, so through that port's vendor association and near the exit; the answer is told from QUIC by the
resolver's address in its header and by its query ID. The name's datagrams leave for that one address under an IPv4
header: some vendors look a name up again for every datagram, which spreads one QUIC connection over a site's several
servers and breaks it. Such a datagram waits while the lookup is under way, and costs one more dict lookup and a new
header after it; the site it counts under stays the header's name. Only datagrams from port 443 go back to the client,
so a lookup's late answer never does.

The relay counts every socket it holds, its UDP sockets client-facing and upstream and its vendor associations' control
connections, against ``udp_relay_max_sockets``, so clients cannot take the kernel's ephemeral ports from the rest of the
gateway. It bounds the relay's file descriptors too, and the gateway keeps the cap within half its open-file limit
(:func:`raise_open_file_limit`), so TCP keeps the rest.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import importlib
import ipaddress
import resource
import secrets
import socket
import time
from abc import ABC, abstractmethod
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from enum import StrEnum
from operator import attrgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

import structlog
from python_socks import ProxyConnectionError, ProxyError

from api.core.dns_query import a_answers, a_query
from api.core.logging import RareWarning, error_text
from api.core.quic_refusal import refusal
from api.core.quic_sni import QuicNameReader, opening_packet
from api.core.socks5 import AddressType, header_length, udp_header
from api.core.vendor_udp import plain_ip
from api.tunnel.sniff import clean_hostname

if TYPE_CHECKING:
    from api.core.vendor_udp import VendorAssociation

logger = structlog.get_logger()

# How often the sweep flushes byte counts, closes idle upstream sockets and keeps sticky bindings fresh.
SWEEP_SECONDS = 5.0
# How long a relay port of the configured range rests once closed before it is bound again, so a client's late
# datagrams for the old association never reach a new one.
PORT_REST_SECONDS = 60.0
# How long an upstream socket may carry no datagram before the sweep closes it: past quic-go's 30 s default idle
# timeout, so a live QUIC connection never changes source port on the vendor's side.
UPSTREAM_IDLE_SECONDS = 120.0
# Upstream sockets one association may hold, one per client source port (a client typically uses 2-3), each with its
# own vendor association; a new one past it takes the place of the least recently used, or is dropped (below).
MAX_UPSTREAMS = 16
# How long the least recently used client source port must have carried nothing before a new port past MAX_UPSTREAMS
# takes its place; while every port is busier the new one is dropped, and QUIC sends again. A port in use is never cut,
# which would only bring it straight back for another vendor association, its datagrams waiting meanwhile.
UPSTREAM_REPLACE_SECONDS = 5.0
# The sockets one relay may hold at once unless told otherwise: the default of ``udp_relay_max_sockets``.
MAX_SOCKETS = 12_000
# The sockets an association needs to carry anything: its client-facing one and the control connection of the vendor
# association its location check went through, both counted from its bind, then its first upstream socket and, after an
# HTTP/3 echo, that port's own vendor control connection. An ASSOCIATE is taken only with that many left under the cap,
# so none is answered with success only to have its first datagram dropped.
ASSOCIATION_SOCKETS = 4
# How long a client source port's own vendor association may take to open, in seconds: the time a TCP-checked
# association leaves its first one. The datagrams that waited for it are dropped past it.
VENDOR_SECONDS = 3.0
# The datagrams of one client source port that may wait while its vendor association opens; later ones are dropped, and
# QUIC sends them again.
VENDOR_DATAGRAMS = 16
# Payload bytes an association counts before handing them to its meter between sweeps.
FLUSH_BYTES = 64 * 1024
# Bytes a transport may hold unsent before datagrams for it are dropped: QUIC recovers from loss, an unbounded queue
# would not.
WRITE_PRESSURE_BYTES = 256 * 1024
# The one destination port relayed (HTTP/3), so residential exits never become a general UDP relay.
QUIC_PORT = 443
# Where Linux says how large a receive buffer an unprivileged socket may ask for.
RMEM_MAX_PATH = Path("/proc/sys/net/core/rmem_max")
# Where Linux counts the network namespace's UDP datagrams, those dropped for a full receive buffer among them.
SNMP_PATH = Path("/proc/net/snmp")
# Bytes read at a time from a control connection, which carries nothing once the association is up.
CONTROL_READ_BYTES = 4096
# A QUIC connection's first client datagrams its site name is read from, when its header names none: a ClientHello takes
# one or two. On a connector with a domain blacklist they are also the most that wait for the name.
NAME_DATAGRAMS = 4
# How long a QUIC connection's datagrams may wait for its name on a connector with a domain blacklist, in seconds.
NAME_WAIT_SECONDS = 0.05
# The Initial packets of a connection the domain blacklist drops that are answered with a refusal, in case the first
# answers are lost; later ones are dropped unanswered.
REFUSALS = 3
# QUIC connections an upstream socket keeps blacklist decisions for, on a connector with a domain blacklist; a new one
# past it drops the least recently used, whose next Initial packet is then read again.
MAX_CONNECTIONS = 8
# How long a connection's blacklist decision is kept once none of its Initial or 0-RTT packets came: a client sends those
# only while its handshake is under way. A later one is read again.
CONNECTION_IDLE_SECONDS = 30.0
# The public resolver a site name a datagram header carries is looked up at, from the upstream socket of the port that
# sent it, so through that port's vendor association and near the exit.
RESOLVER = ("1.1.1.1", 53)
# How long a site name's lookup may take before its datagrams go by name, in seconds: a vendor's relay answered in
# 0.1-0.5 s from US, GB and AU exits. The query is sent again halfway, in case the first was lost.
LOOKUP_SECONDS = 1.5
# The datagrams that may wait for one site name's lookup, of all its connections together; later ones are dropped, and
# QUIC sends them again.
LOOKUP_DATAGRAMS = 16
# Lookups one association may have under way at once; a new site name past it goes by name for the association's life.
MAX_LOOKUPS = 8
# Site names an association keeps the outcome of their lookup for; a new one past it forgets the least recently used
# settled one, which is looked up again if it comes back.
MAX_PINS = 256

_QUIC_PORT_BYTES = QUIC_PORT.to_bytes(2, "big")
_DOMAIN = AddressType.DOMAIN.value
# The header a lookup's query goes to the vendor's relay under.
_RESOLVER_HEADER = udp_header(*RESOLVER)
# A pinned datagram's header: RSV, FRAG and the IPv4 address type, then the address and the port, in that many bytes.
_PINNED_PREFIX = bytes((0, 0, 0, AddressType.IPV4.value))
_PINNED_HEADER_LENGTH = 10
# The aioquic modules the QUIC name reader and refusal import on first use, loaded as the relay starts.
_AIOQUIC_MODULES = (
    "aioquic.buffer",
    "aioquic.quic.crypto",
    "aioquic.quic.packet",
    "aioquic.quic.packet_builder",
)

# A datagram's source as asyncio reports it: (host, port), and flow and scope for IPv6.
_Address = tuple[str, int] | tuple[str, int, int, int]
# Payload bytes (sent, received) by the site name of the QUIC connection they belong to, None when it has none.
type SiteCounts = dict[str | None, tuple[int, int]]
# On a connector with a domain blacklist, a datagram's site name and the header bytes it came from (None for none): the
# port's name once that datagram is the first of it to reach the vendor.
_Naming = tuple[str | None, bytes | None]
# Opens another vendor association in the association's own vendor session, as the proxy server rendered it.
type VendorOpener = Callable[[], Awaitable[VendorAssociation]]


class Direction(StrEnum):
    """Which way relayed datagrams went: the ``direction`` of ``gateway_udp_bytes_total`` and ``gateway_udp_datagrams_total``."""

    # From the client to the vendor's relay.
    SENT = "sent"
    # From the vendor's relay back to the client.
    RECEIVED = "received"


class DropReason(StrEnum):
    """Why a datagram was dropped: the ``reason`` of ``gateway_udp_dropped_total``."""

    # Not from the client's IP (or the source port it named), not from the vendor's relay IP, or before relaying began.
    SOURCE = "source"
    # RSV or FRAG not zero, an unknown address type, or shorter than its header.
    HEADER = "header"
    # A destination port other than QUIC_PORT.
    PORT = "port"
    # The transport it was to leave on held more than WRITE_PRESSURE_BYTES, or the socket would have blocked.
    WRITE_PRESSURE = "write_pressure"
    # No upstream socket could be made for the client's source port, or sending on it failed.
    SOCKET = "socket"
    # It opened a new QUIC connection without room under ``max_sockets`` for its sockets, its upstream socket and, when
    # it needs a vendor association of its own, that one's control connection: apart from SOCKET, since raising the
    # setting or adding gateways cures it, not the kernel. Or it opened one while each of its association's
    # MAX_UPSTREAMS ports carried a datagram within UPSTREAM_REPLACE_SECONDS.
    AT_CAPACITY = "at_capacity"
    # From a QUIC connection to a site the connector's domain blacklist lists; its first Initial packets are answered
    # with a refusal.
    DOMAIN = "domain"
    # It came while ``LOOKUP_DATAGRAMS`` already waited for its site name's lookup; QUIC sends it again.
    LOOKUP = "lookup"
    # From the vendor's relay with a source port other than QUIC_PORT in its header, such as a late answer to a site
    # name's lookup.
    REPLY_PORT = "reply_port"
    # It waited for its client source port's own vendor association, which failed to open or took past VENDOR_SECONDS,
    # or whose port closed first, or came while VENDOR_DATAGRAMS already waited; QUIC sends it again.
    VENDOR = "vendor"


class NameSource(StrEnum):
    """Where a QUIC connection's site name came from once settled: the ``name`` of ``gateway_udp_connections_total``."""

    # Its SOCKS5 UDP header named the site, which is where the vendor sends it.
    HEADER = "header"
    # Read from the ClientHello in its first datagrams, its header naming an IP.
    HANDSHAKE = "handshake"
    # Neither: no readable name in its first datagrams or within the wait, or it ended first.
    UNKNOWN = "unknown"


class LookupResult(StrEnum):
    """How a site name a datagram header carried was looked up: the ``result`` of ``gateway_udp_lookups_total``."""

    # The resolver answered near the exit: the name's datagrams leave for its first global unicast IPv4 address.
    PINNED = "pinned"
    # No such answer within ``LOOKUP_SECONDS``, the port it was asked from closed first, or ``MAX_LOOKUPS`` under way:
    # the name's datagrams go by name, for the vendor to look up.
    FALLBACK = "fallback"


class AssociateRefusal(StrEnum):
    """Why a UDP ASSOCIATE was refused without a failure-log entry: the ``reason`` of ``gateway_udp_associate_refused_total``."""

    # Every port of the configured range is bound or resting.
    NO_PORT = "no_port"
    # The client-facing socket could not be bound: no file descriptor free, or the address refused.
    NO_SOCKET = "no_socket"
    # The relay has fewer than ``ASSOCIATION_SOCKETS`` left under ``max_sockets`` (``udp_relay_max_sockets``).
    AT_CAPACITY = "at_capacity"
    # No connector of the project takes UDP, or none of those reserving the country asked for.
    NO_UDP_CONNECTOR = "no_udp_connector"
    # The session is held to a connector that takes no UDP.
    HELD_WITHOUT_UDP = "held_without_udp"
    # The project intercepts TLS, whose rules cannot see inside QUIC.
    INTERCEPTING = "intercepting"
    # This gateway's relay is off (``udp_relay_enabled``): answered as not supported.
    RELAY_OFF = "relay_off"


class AssociationEnd(StrEnum):
    """What ended an association that ran."""

    # The client closed its control connection, or it failed.
    CLIENT_CLOSED = "client_closed"
    # The vendor closed the control connection of the vendor association the location check went through, or keepalive
    # gave it up.
    VENDOR_CLOSED = "vendor_closed"
    # A flush its meter refused: a traffic cap with the interrupt action.
    NOT_ALLOWED = "not_allowed"
    # Its connector no longer takes UDP in the snapshot in force.
    NO_UDP = "no_udp"
    # Closed by the gateway: the relay stopping.
    STOPPED = "stopped"


class AssociationHooks(Protocol):
    """What an association asks of the request it serves at each flush, sweep and QUIC connection; the ASSOCIATE
    handler supplies it."""

    def flush(self, counts: SiteCounts) -> bool:
        """Count the payload bytes sent to and received from the vendor since the last flush, by site name; False ends
        the association."""
        ...

    def count_connection(self, name: str | None, answered: bool, latency_ms: float) -> None:
        """Count one QUIC connection once, when it is answered or ends unanswered, its name settled: answered, its
        first answer came ``latency_ms`` after its first datagram."""
        ...

    def filters_names(self) -> bool:
        """Whether the connector's domain filter in force checks QUIC connections by name (it has a blacklist)."""
        ...

    def allows(self, name: str) -> bool:
        """Whether the connector's domain filter in force lets a QUIC connection to ``name`` through."""
        ...

    def takes_udp(self) -> bool:
        """Whether the association's connector still takes UDP in the snapshot in force; asked after each flush."""
        ...

    def hold(self) -> None:
        """Keep the session's sticky binding fresh, as a request through the proxy would; called on each sweep."""
        ...


class RelayUnavailableError(Exception):
    """No client-facing socket could be had for an ASSOCIATE; ``reason`` says why, already counted and logged."""

    def __init__(self, reason: AssociateRefusal) -> None:
        super().__init__(f"No UDP relay socket: {reason.value}")
        self.reason = reason


class RelayOffError(Exception):
    """This gateway's relay is off: an ASSOCIATE is answered as not supported, already counted as ``relay_off``."""


class BaseUdpRelay(ABC):
    """The gateway's UDP relay, on (:class:`UdpRelay`) or off (:class:`UdpRelayOff`): what the proxy listener's
    ASSOCIATE handlers and the gateway's telemetry ask of it.

    One per gateway, started and stopped with the proxy listener, its counters this gateway's since it started.

    Args:
        advertise_host: The IPv4 address ASSOCIATE replies name; empty for the control connection's local address.
    """

    def __init__(self, advertise_host: str = "") -> None:
        self.advertise_host = advertise_host
        # Associations set up and their setup time in seconds; refusals counted here; payload bytes and datagrams
        # relayed, counted at each flush; datagrams dropped; QUIC connections, as each one's name settles; and site
        # names looked up, as each lookup ends.
        self.setups = 0
        self.setup_seconds = 0.0
        self.refused: Counter[AssociateRefusal] = Counter()
        self.bytes: Counter[Direction] = Counter()
        self.datagrams: Counter[Direction] = Counter()
        self.dropped: Counter[DropReason] = Counter()
        self.connections: Counter[NameSource] = Counter()
        self.lookups: Counter[LookupResult] = Counter()

    @property
    @abstractmethod
    def associations(self) -> int:
        """Associations open now, from their bind to their close."""

    def advertised(self, local_host: str) -> str:
        """The address an ASSOCIATE reply names for an association bound on ``local_host``."""
        return self.advertise_host or plain_ip(local_host)

    @abstractmethod
    def admit(self) -> None:
        """Take in an ASSOCIATE, before anything else is done with it.

        Raises:
            RelayOffError: the relay is off, counted as ``relay_off``.
        """

    @abstractmethod
    async def associate(
        self, local_host: str, client_host: str, client_port: int = 0
    ) -> UdpAssociation:
        """A new association, its client-facing socket bound on ``local_host``, taking datagrams from ``client_host``.

        Args:
            client_port: the only source port taken, when the client named one in its request; 0 for any.

        Raises:
            RelayUnavailableError: the relay has too few sockets left for an association, every port of the range is
                bound or resting, or no socket could be bound.
            RelayOffError: the relay is off, counted as ``relay_off``.
        """

    def refuse(self, reason: AssociateRefusal) -> None:
        """Count an ASSOCIATE refused by design (no UDP connector, held without UDP, intercepting)."""
        self.refused[reason] += 1

    def record_setup(self, seconds: float) -> None:
        """Count an association set up and answered, ``seconds`` after its request arrived."""
        self.setups += 1
        self.setup_seconds += seconds

    @abstractmethod
    def fit_open_file_limit(self, limit: int) -> None:
        """Keep the socket cap within half the process's open-file limit ``limit`` (``resource.RLIM_INFINITY`` for
        none), before :meth:`start`."""

    @abstractmethod
    async def start(self) -> None:
        """Start with the proxy listener."""

    @abstractmethod
    async def stop(self) -> None:
        """Stop after the proxy listener, closing the associations left; a second call does nothing."""


class UdpRelay(BaseUdpRelay):
    """The relay on: the client-facing ports it hands out, the associations live on them, and their sweep.

    Args:
        advertise_host: The IPv4 address ASSOCIATE replies name; empty for the control connection's local address.
        port_range: The first and last client-facing port, handed out in turn; None for the kernel's choice.
        max_sockets: The sockets it may hold at once, its UDP sockets and its vendor associations' control connections
            together: up to 34 per association, its client-facing socket and its verified vendor association's control
            connection, and for each of up to ``MAX_UPSTREAMS`` client source ports an upstream socket and the control
            connection of the port's own vendor association.
        clock: Monotonic seconds, for idle sockets and resting ports; tests pass their own.
    """

    def __init__(
        self,
        advertise_host: str = "",
        port_range: tuple[int, int] | None = None,
        *,
        max_sockets: int = MAX_SOCKETS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(advertise_host)
        self.clock = clock
        self.max_sockets = max_sockets
        # Sockets held now: a UDP socket counted from its bind until the relay closes it, or hands it to its transport
        # to close, which it does within a loop turn; a vendor control connection from before it opens until closed.
        self.sockets = 0
        self._at_capacity = RareWarning(
            "UDP relay at its socket cap: new UDP ASSOCIATEs are refused and new QUIC connections dropped",
            setting="OCTOPROX_UDP_RELAY_MAX_SOCKETS",
        )
        self._range = port_range
        self._receive_buffer = _rmem_max()
        self._live: set[UdpAssociation] = set()
        # Ports of the range bound now, when each closed one was released, and where the round robin goes on.
        self._bound: set[int] = set()
        self._released: dict[int, float] = {}
        self._next = 0
        # Tasks wrapping upstream sockets in transports, kept until they finish.
        self._tasks: set[asyncio.Task[None]] = set()
        self._sweeper: asyncio.Task[None] | None = None

    @property
    def associations(self) -> int:
        return len(self._live)

    def admit(self) -> None:
        """Take every ASSOCIATE."""

    async def associate(
        self, local_host: str, client_host: str, client_port: int = 0
    ) -> UdpAssociation:
        local_host, client_host = plain_ip(local_host), plain_ip(client_host)
        if not self.has_room(ASSOCIATION_SOCKETS):
            self.refused[AssociateRefusal.AT_CAPACITY] += 1
            self.warn_at_capacity()
            raise RelayUnavailableError(AssociateRefusal.AT_CAPACITY)
        for port in self._free_ports():
            association = UdpAssociation(self, client_host, client_port)
            try:
                await association.open(local_host, port)
            except OSError as exc:
                association.close()
                if port and exc.errno == errno.EADDRINUSE:
                    # Something else holds this port of the range: the next one.
                    continue
                raise self._unavailable(AssociateRefusal.NO_SOCKET, local_host, exc) from exc
            except BaseException:
                association.close()
                raise
            return association
        raise self._unavailable(AssociateRefusal.NO_PORT, local_host)

    def sweep(self) -> None:
        """Flush every running association, close its idle upstream sockets and keep its session's binding fresh."""
        now = self.clock()
        for association in list(self._live):
            association.sweep(now)

    def fit_open_file_limit(self, limit: int) -> None:
        """Lower the cap to half of ``limit`` when ``limit`` is under twice the cap, and say so."""
        if limit == resource.RLIM_INFINITY or limit >= 2 * self.max_sockets:
            return
        configured, self.max_sockets = self.max_sockets, limit // 2
        logger.warning(
            "UDP relay socket cap lowered to half the open-file limit: a higher container open-file limit "
            "(ulimits nofile in compose) raises it",
            setting="OCTOPROX_UDP_RELAY_MAX_SOCKETS",
            configured_max_sockets=configured,
            max_sockets=self.max_sockets,
            open_file_limit=limit,
        )

    async def start(self) -> None:
        """Load aioquic for the QUIC name reader and refusal, and start the sweep; a second call does nothing."""
        if self._sweeper is None:
            # Imported on first use instead, they would stall the event loop for tens of milliseconds inside a datagram
            # callback; loaded here, they cost nothing on a gateway with the relay off.
            for module in _AIOQUIC_MODULES:
                importlib.import_module(module)
            self._sweeper = asyncio.create_task(self._sweep_forever(), name="udp_relay_sweep")

    async def stop(self) -> None:
        """Stop the sweep and close the associations left, each handing its last counts over; a second call does nothing."""
        sweeper, self._sweeper = self._sweeper, None
        if sweeper is not None:
            sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweeper
        for association in list(self._live):
            association.close()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def has_room(self, sockets: int) -> bool:
        """Whether the relay may hold ``sockets`` more."""
        return self.sockets + sockets <= self.max_sockets

    def bound_socket(self, host: str, port: int) -> socket.socket:
        """A non-blocking UDP socket bound on ``host`` and ``port`` (0 for the kernel's choice), with the largest receive
        buffer an unprivileged socket may have, so a stalled loop loses fewer datagrams; counted until
        :meth:`socket_closed`.

        Raises:
            OSError: no socket could be made, or the address refused the bind.
        """
        sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setblocking(False)
            if self._receive_buffer:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self._receive_buffer)
            sock.bind((host, port))
        except OSError:
            sock.close()
            raise
        self.sockets += 1
        return sock

    def take_socket(self) -> None:
        """Count a vendor control connection, from before it opens, until :meth:`socket_closed`."""
        self.sockets += 1

    def socket_closed(self, count: int = 1) -> None:
        """Count ``count`` sockets :meth:`bound_socket` made or :meth:`take_socket` counted as closed; their holder
        calls it once for each."""
        self.sockets -= count

    def warn_at_capacity(self) -> None:
        """Warn, at most once a minute, that the relay holds as many sockets as it may."""
        self._at_capacity.warn(max_sockets=self.max_sockets)

    def spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Run ``coro`` as a task kept until it finishes; the task."""
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def opened(self, association: UdpAssociation) -> None:
        """Take a newly bound association into the live ones, its port out of the round robin."""
        self._live.add(association)
        if self._range is not None:
            self._bound.add(association.port)

    def released(self, association: UdpAssociation) -> None:
        """Let a closed association go; its port of the range rests before it is bound again once a reply named it to
        the client, whose late datagrams could reach the next association on it otherwise."""
        self._live.discard(association)
        if association.port in self._bound:
            self._bound.discard(association.port)
            if association.advertised:
                self._released[association.port] = self.clock()

    def _free_ports(self) -> Iterator[int]:
        """The ports to try binding, in round-robin order from the last one handed out; 0 (the kernel's choice) without a range."""
        if self._range is None:
            yield 0
            return
        first, last = self._range
        size = last - first + 1
        start, now = self._next, self.clock()
        for step in range(size):
            index = (start + step) % size
            port = first + index
            if port in self._bound:
                continue
            released = self._released.get(port)
            if released is not None:
                if now - released < PORT_REST_SECONDS:
                    continue
                del self._released[port]
            self._next = (index + 1) % size
            yield port

    def _unavailable(
        self, reason: AssociateRefusal, local_host: str, exc: OSError | None = None
    ) -> RelayUnavailableError:
        self.refused[reason] += 1
        logger.warning(
            "UDP ASSOCIATE refused: no relay socket free",
            reason=reason.value,
            host=local_host,
            error=error_text(exc) if exc is not None else None,
        )
        return RelayUnavailableError(reason)

    async def _sweep_forever(self) -> None:
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            try:
                self.sweep()
            except Exception as exc:
                logger.warning("UDP relay sweep failed", error=error_text(exc))


class UdpRelayOff(BaseUdpRelay):
    """The relay of a gateway with ``udp_relay_enabled`` off, and of a listener given none: :meth:`admit` and
    :meth:`associate` alike refuse every ASSOCIATE, so the client uses TCP; it binds nothing and runs no sweep."""

    def __init__(self) -> None:
        super().__init__()
        # Its one count, reported from zero.
        self.refused[AssociateRefusal.RELAY_OFF] = 0

    @property
    def associations(self) -> int:
        return 0

    def admit(self) -> None:
        raise self._off()

    async def associate(
        self, local_host: str, client_host: str, client_port: int = 0
    ) -> UdpAssociation:
        raise self._off()

    def fit_open_file_limit(self, limit: int) -> None:
        """No sockets to cap."""

    async def start(self) -> None:
        """Nothing to start: say that the relay is off."""
        logger.info(
            "UDP relay off: SOCKS5 UDP ASSOCIATE is answered as not supported, so HTTP/3 clients fall back to TCP",
            setting="OCTOPROX_UDP_RELAY_ENABLED",
        )

    async def stop(self) -> None:
        """Nothing to stop."""

    def _off(self) -> RelayOffError:
        """Count an ASSOCIATE refused because the relay is off; the error to raise."""
        self.refused[AssociateRefusal.RELAY_OFF] += 1
        return RelayOffError()


class UdpAssociation:
    """One client's UDP ASSOCIATE on this gateway: its client-facing socket, and an upstream socket per client source
    port, each counted as one QUIC connection and with a vendor association of its own in the association's vendor
    session.

    ``open`` binds, ``run`` relays until the first end event, and ``close`` tears everything down, once, whoever calls it.
    """

    def __init__(self, owner: UdpRelay, client_host: str, client_port: int) -> None:
        self._owner = owner
        self._clock = owner.clock
        # Datagrams are taken from this IP only, and from this source port when the client named one (0 for any).
        self.client_host = client_host
        self.client_port = client_port
        # The client-facing port, once bound, and whether a reply named it to the client.
        self.port = 0
        self.advertised = False
        self.closed = False
        # Whether the client-facing socket is bound and not yet closed; the relay counts it, and the control connection
        # of the vendor association the proxy server opens for it, until close.
        self._socket_open = False
        self._client_side = _ClientSide(self)
        # Set by run: the vendor association the location check went through, and that one again until a client source
        # port takes it (None from the start when the echo ran through it); what opens one for each other port, in the
        # same vendor session; where the first one's relay takes datagrams; and the request's hooks.
        self._vendor: VendorAssociation | None = None
        self._unused: VendorAssociation | None = None
        self._open_vendor: VendorOpener | None = None
        self._relay: tuple[str, int] | None = None
        self._hooks: AssociationHooks | None = None
        # An upstream socket per client source port.
        self._upstreams: dict[int, _Upstream] = {}
        # The lookups of the site names headers carried, by the header bytes of each name, least recently used first,
        # and those under way.
        self._pins: OrderedDict[bytes, _Pin] = OrderedDict()
        self._lookups = 0
        # Payload bytes of the connections closed since the last flush, by site name.
        self._retired: SiteCounts = {}
        # Payload bytes relayed since the last flush, which comes at FLUSH_BYTES, and datagrams relayed since.
        self._unflushed = 0
        self._sent_datagrams = 0
        self._received_datagrams = 0
        self._end: asyncio.Future[AssociationEnd] = asyncio.get_running_loop().create_future()

    async def open(self, local_host: str, port: int) -> None:
        """Bind the client-facing socket on ``local_host`` and ``port`` (0 for the kernel's choice), and start receiving.

        Bound here rather than by the event loop, which on uvloop words a port in use without its errno.
        """
        sock = self._owner.bound_socket(local_host, port)
        # The control connection of its first vendor association counts from here, before the proxy server opens it.
        self._owner.take_socket()
        self._socket_open = True
        self.port = sock.getsockname()[1]
        await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: self._client_side, sock=sock
        )
        self._owner.opened(self)

    async def run(
        self,
        client_reader: asyncio.StreamReader,
        vendor: VendorAssociation,
        open_vendor: VendorOpener,
        hooks: AssociationHooks,
        *,
        echoed: bool = False,
    ) -> AssociationEnd:
        """Relay between the client and the vendor until the client closes its control connection or the vendor closes
        ``vendor``'s, a flush ends the association, or the relay closes it; closed when it returns or is cancelled.

        ``vendor`` is the vendor association the location check went through. The first client source port takes it,
        unless ``echoed`` says the HTTP/3 echo ran through it from a socket of its own; every other port opens its own
        with ``open_vendor``, in the same vendor session.
        """
        self._vendor = vendor
        # After an echo, a relay that answers the socket that sent last, or copies every answer to each socket that
        # sent, would hand the port the echo's late datagrams, and keep sending to the echo's closed socket, whose port
        # another socket of the gateway may hold by then.
        self._unused = None if echoed else vendor
        self._open_vendor = open_vendor
        self._hooks = hooks
        self._relay = vendor.relay
        watchers = (
            asyncio.create_task(self._watch(client_reader, AssociationEnd.CLIENT_CLOSED)),
            asyncio.create_task(self._watch(vendor.reader, AssociationEnd.VENDOR_CLOSED)),
        )
        try:
            return await self._end
        finally:
            for watcher in watchers:
                watcher.cancel()
            self.close()

    def sweep(self, now: float) -> None:
        """Close upstream sockets idle for ``UPSTREAM_IDLE_SECONDS``, forget blacklist decisions idle for
        ``CONNECTION_IDLE_SECONDS``, flush, and keep the session's binding fresh."""
        hooks = self._hooks
        if hooks is None or self.closed:
            return
        for upstream in list(self._upstreams.values()):
            if now - upstream.last_used >= UPSTREAM_IDLE_SECONDS:
                self._close_upstream(upstream)
            elif upstream.connections:
                upstream.forget(now)
        if self._flush():
            hooks.hold()

    def close(self) -> None:
        """Close every socket and every vendor control connection, counting each QUIC connection not counted yet, then
        hand the counts not yet flushed to the hooks; once."""
        if self.closed:
            return
        self.closed = True
        self._owner.released(self)
        if self._client_side.transport is not None:
            self._client_side.transport.close()
        if self._socket_open:
            # Its transport closes it, or closes it as it arrives (_ClientSide.connection_made); the first vendor
            # association, closed below or by the proxy server, counted with it.
            self._socket_open = False
            self._owner.socket_closed(2)
        for upstream in self._upstreams.values():
            self._retire(upstream)
        self._upstreams.clear()
        for pin in self._pins.values():
            if pin.task is not None:
                # Its datagrams waiting are dropped with it.
                pin.task.cancel()
        self._pins.clear()
        if self._vendor is not None:
            self._vendor.close()
        if self._hooks is not None:
            counts = self._take_counts()
            if counts:
                self._hooks.flush(counts)
        if not self._end.done():
            self._end.set_result(AssociationEnd.STOPPED)

    def _finish(self, end: AssociationEnd) -> None:
        if not self._end.done():
            self._end.set_result(end)
        self.close()

    async def _watch(self, reader: asyncio.StreamReader, end: AssociationEnd) -> None:
        """Wait for ``reader``'s connection to end, whatever it sends meanwhile, then end the association with ``end``."""
        with contextlib.suppress(OSError):
            while await reader.read(CONTROL_READ_BYTES):
                pass
        self._finish(end)

    def _flush(self) -> bool:
        """Hand the counts to the hooks; False, with the association ended, when it may not go on."""
        hooks = self._hooks
        assert hooks is not None  # flushes start with run
        if not hooks.flush(self._take_counts()):
            self._finish(AssociationEnd.NOT_ALLOWED)
            return False
        if not hooks.takes_udp():
            self._finish(AssociationEnd.NO_UDP)
            return False
        return True

    def _take_counts(self) -> SiteCounts:
        """The payload bytes sent and received since the last flush by site name, of every connection whose name settled
        and every closed one, added to the relay's totals and started again; a connection being named keeps its own."""
        counts, self._retired = self._retired, {}
        for upstream in self._upstreams.values():
            if upstream.settled and (upstream.sent or upstream.received):
                _add(counts, upstream.name, upstream.sent, upstream.received)
                upstream.sent = upstream.received = 0
        owner = self._owner
        for sent, received in counts.values():
            owner.bytes[Direction.SENT] += sent
            owner.bytes[Direction.RECEIVED] += received
        owner.datagrams[Direction.SENT] += self._sent_datagrams
        owner.datagrams[Direction.RECEIVED] += self._received_datagrams
        self._unflushed = self._sent_datagrams = self._received_datagrams = 0
        return counts

    def _drop(self, reason: DropReason) -> None:
        self._owner.dropped[reason] += 1

    def _read_name(self, upstream: _Upstream, data: bytes, length: int) -> None:
        """Read the port's site name from one of its datagrams (``length`` its header's), on a connector without a
        domain blacklist, where nothing waits for it."""
        source = upstream.read_name(data, length)
        if source is not None:
            self._named(upstream, source)

    def _named(self, upstream: _Upstream, source: NameSource) -> None:
        """The port's name just settled: counted, and its one request too if it was answered meanwhile."""
        self._owner.connections[source] += 1
        if upstream.latency_ms is not None:
            self._count(upstream)

    def _filter(self, upstream: _Upstream, data: bytes, length: int) -> None:
        """Send a client datagram on, or drop it, on a connector with a domain blacklist: by the site its header names,
        else by its QUIC connection's, read from the connection's first datagrams while they wait."""
        if data[3] == AddressType.DOMAIN:
            raw = data[5 : length - 2]
            # The header bytes the port's name came from need no cleaning again.
            name = (
                upstream.name
                if raw == upstream.header_name
                else clean_hostname(raw.decode("latin-1"))
            )
            if name is not None:
                if not upstream.settled:
                    upstream.header_name = raw
                    self._named(upstream, upstream.settle(name, NameSource.HEADER))
                self._judge(upstream, None, data, length, name, raw)
                return
        opening = opening_packet(data, length)
        if opening is None:
            # A short header or a Handshake packet, which a client sends once its server answered, so its connection
            # passed; or nothing readable as QUIC, which passes as an unknown name does.
            self._pass_unnamed(upstream, data, length)
            return
        key = data[3 : length - 2] + opening[0]
        now = self._clock()
        connection = upstream.connections.get(key)
        if connection is None:
            reader = QuicNameReader()
            connection = _Connection(key, now, reader)
            # The whole datagram is read: an Initial coalesced after a 0-RTT packet can open a connection too.
            connection.read(data[length:])
            if not reader.opened:
                # No Initial under keys from its own ID: after its server's first Initial a client sends to the server's
                # ID under the keys of its first (RFC 9001 section 5.2), so its server answered and it passed; or 0-RTT
                # alone, early data no server reads without the ClientHello. Tried again for each such datagram, so a
                # new ClientHello sent to a known ID is still read.
                self._pass_unnamed(upstream, data, length)
                return
            upstream.keep(connection)
        else:
            connection.last_used = now
            if connection.settled:
                self._judge(upstream, connection, data, length, connection.name, None)
                return
            connection.read(data[length:])
        if not connection.settled:
            self._hold(upstream, connection, data, length)
            return
        self._settled(upstream, connection)
        if not upstream.closed:
            self._judge(upstream, connection, data, length, connection.name, None)

    def _hold(self, upstream: _Upstream, connection: _Connection, data: bytes, length: int) -> None:
        """Keep a datagram, in order, until its connection's name settles: after at most ``NAME_DATAGRAMS`` of them or
        ``NAME_WAIT_SECONDS``, the name then unknown."""
        waiting = connection.waiting
        if waiting is None:
            waiting = connection.waiting = []
            loop = asyncio.get_running_loop()
            connection.timer = loop.call_later(
                NAME_WAIT_SECONDS, self._waited, upstream, connection
            )
        waiting.append((data, length))

    def _waited(self, upstream: _Upstream, connection: _Connection) -> None:
        """The wait for a connection's name ran out: its name is unknown, and the datagrams that waited go on."""
        connection.timer = None
        if not upstream.closed and not connection.settled:
            connection.settle(None, NameSource.UNKNOWN)
            self._settled(upstream, connection)

    def _settled(self, upstream: _Upstream, connection: _Connection) -> None:
        """A connection's name just settled: the port's too when it had none, and the datagrams that waited for it sent
        or dropped, in order."""
        if not upstream.settled:
            self._named(upstream, upstream.settle(connection.name, connection.source))
        for data, length in connection.stop_waiting():
            if upstream.closed:
                break
            self._judge(upstream, connection, data, length, connection.name, None)

    def _judge(
        self,
        upstream: _Upstream,
        connection: _Connection | None,
        data: bytes,
        length: int,
        name: str | None,
        raw: bytes | None,
    ) -> None:
        """Send a client datagram on, unless the connector's domain blacklist lists ``name``, its site: then drop it and
        answer it with a refusal. ``raw`` is the header bytes the name came from; None for its connection's name."""
        hooks = self._hooks
        assert hooks is not None  # datagrams are relayed only once run set them
        if name is not None and not hooks.allows(name):
            self._drop(DropReason.DOMAIN)
            self._refuse(upstream, connection, data, length)
            return
        self._pass(upstream, data, length, name, raw)

    def _pass_unnamed(self, upstream: _Upstream, data: bytes, length: int) -> None:
        """Send on a datagram of no connection the blacklist judges, the port named as unknown if it had no name yet."""
        if not upstream.settled:
            self._named(upstream, upstream.settle(None, NameSource.UNKNOWN))
        self._pass(upstream, data, length, None, None)

    def _pass(
        self, upstream: _Upstream, data: bytes, length: int, name: str | None, raw: bytes | None
    ) -> None:
        """Send on a datagram the blacklist let through. The first to reach the vendor names the port's one request, so
        it never counts under a site the blacklist kept from the exit, nor under one a lookup held back."""
        self._send(upstream, data, length, None if upstream.forwarded else (name, raw))

    def _send(
        self, upstream: _Upstream, data: bytes, length: int, naming: _Naming | None = None
    ) -> None:
        """Send a client datagram on to the vendor's relay and count it; one whose header names a site leaves for the
        address looked up for it near the exit, once that lookup ends, or by name without one. ``naming`` names the
        port if the datagram is the first of it to reach the vendor. Until the port's own vendor association is open
        the datagram waits for it, so a lookup is only ever asked through an open one."""
        if upstream.relay is None:
            self._wait(upstream, data, length, naming)
            return
        if data[3] == _DOMAIN:
            raw = data[5 : length - 2]
            pins = self._pins
            pin = pins.get(raw)
            if pin is None:
                pin = self._look_up(raw, upstream)
            else:
                # Least recently used first, so a name still in use is never the one forgotten.
                pins.move_to_end(raw)
            waiting = pin.waiting
            if waiting is not None:
                if len(waiting) >= LOOKUP_DATAGRAMS:
                    self._drop(DropReason.LOOKUP)
                else:
                    waiting.append((upstream, data, length, naming))
                return
            if pin.prefix is not None:
                data, length = pin.prefix + data[length - 2 :], _PINNED_HEADER_LENGTH
        self._forward(upstream, data, length, naming)

    def _forward(
        self, upstream: _Upstream, data: bytes, length: int, naming: _Naming | None
    ) -> None:
        """Send a client datagram on to the vendor's relay as it is, and count it; the port's first to go names it by
        ``naming``, when given."""
        dropped = upstream.send(data)
        if dropped is not None:
            self._drop(dropped)
            return
        if not upstream.forwarded:
            upstream.forwarded = True
            if naming is not None:
                upstream.name, upstream.header_name = naming
        upstream.last_used = self._clock()
        size = len(data) - length
        upstream.sent += size
        self._sent_datagrams += 1
        self._unflushed += size
        if self._unflushed >= FLUSH_BYTES:
            self._flush()

    def _look_up(self, raw: bytes, upstream: _Upstream) -> _Pin:
        """The lookup of the site name a header carries as ``raw``, started from ``upstream``'s socket; settled at once,
        to go by name, for a name that is no host name or with ``MAX_LOOKUPS`` under way."""
        pins = self._pins
        if len(pins) >= MAX_PINS:
            # The least recently used settled one: one under way holds datagrams.
            for key, held in pins.items():
                if held.waiting is None:
                    del pins[key]
                    break
        pin = pins[raw] = _Pin()
        name = clean_hostname(raw.decode("latin-1"))
        if name is None:
            pin.settle(None)
        elif self._lookups >= MAX_LOOKUPS:
            self._owner.lookups[LookupResult.FALLBACK] += 1
            logger.debug(
                "UDP relay lookup fell back: the name goes by name",
                name=name,
                reason="too many lookups under way",
            )
            pin.settle(None)
        else:
            self._lookups += 1
            pin.task = self._owner.spawn(self._resolve(raw, pin, name, upstream))
        return pin

    async def _resolve(self, raw: bytes, pin: _Pin, name: str, upstream: _Upstream) -> None:
        """Look ``name`` up near the exit from ``upstream``'s socket, then send the datagrams that waited for it: to its
        address, or by name without one. When that port closed first, the name is looked up again on its next
        datagram, from that one's port."""
        address: bytes | None = None
        reason = "lookup failed"
        try:
            address, reason = await self._query(name, upstream)
        except Exception as exc:
            logger.warning("UDP relay lookup failed", name=name, error=error_text(exc))
        finally:
            self._lookups -= 1
        if self.closed:
            return
        self._owner.lookups[LookupResult.FALLBACK if address is None else LookupResult.PINNED] += 1
        if address is None:
            logger.debug(
                "UDP relay lookup fell back: the name goes by name", name=name, reason=reason
            )
        else:
            logger.debug("UDP relay lookup pinned", name=name, address=socket.inet_ntoa(address))
        closed_first = address is None and upstream.closed
        for waiter, data, length, naming in pin.settle(address):
            if self.closed:
                break
            if not waiter.closed:
                self._send(waiter, data, length, naming)
        if closed_first and self._pins.get(raw) is pin:
            del self._pins[raw]

    async def _query(self, name: str, upstream: _Upstream) -> tuple[bytes | None, str]:
        """The first global unicast IPv4 address of ``name``, asked of ``RESOLVER`` from ``upstream``'s socket, so
        through its vendor association, and why it may be None: no such answer within ``LOOKUP_SECONDS``, or the port
        closed first."""
        if upstream.closed:
            return None, "its port closed first"
        loop = asyncio.get_running_loop()
        answer: asyncio.Future[bytes | None] = loop.create_future()
        query_id = upstream.ask(name, answer)
        query = _RESOLVER_HEADER + a_query(name, query_id)
        again = loop.call_later(LOOKUP_SECONDS / 2, upstream.send_query, query)
        try:
            upstream.send_query(query)
            address = await asyncio.wait_for(answer, LOOKUP_SECONDS)
        except TimeoutError:
            return None, "no answer in time"
        finally:
            again.cancel()
            upstream.drop_query(query_id)
        if address is None and upstream.closed:
            return None, "its port closed first"
        return address, "an error answer or no global unicast IPv4 address"

    def _refuse(
        self, upstream: _Upstream, connection: _Connection | None, data: bytes, length: int
    ) -> None:
        """Answer a client datagram the domain blacklist dropped with a QUIC refusal, when it carries an Initial packet
        and its connection has had fewer than ``REFUSALS`` answers, so its client gives up at once rather than at its
        timeout. Under write pressure none is sent, and a later Initial takes its place."""
        if connection is None:
            # Judged by the name its header carries: its answers count against the connection its Initial packet's
            # Destination Connection ID and that name make.
            opening = opening_packet(data, length)
            if opening is None or not opening[1]:
                return
            key = data[3 : length - 2] + opening[0]
            now = self._clock()
            connection = upstream.connections.get(key)
            if connection is None:
                connection = upstream.keep(_Connection(key, now, None))
            connection.last_used = now
        if connection.refusals >= REFUSALS:
            return
        client = self._client_side.transport
        assert client is not None  # its datagrams are what is answered
        if client.get_write_buffer_size() > WRITE_PRESSURE_BYTES:  # type: ignore[attr-defined]
            return
        packet = refusal(data[length:])
        if packet is None:
            return
        connection.refusals += 1
        # Under the datagram's own header, so the client's SOCKS5 library hands it to the connection that sent to that
        # address.
        client.sendto(data[:length] + packet, (self.client_host, upstream.port))

    def _answered(self, upstream: _Upstream, now: float) -> None:
        """A connection's first answer came at ``now``: it succeeded, counted as soon as its name settles."""
        upstream.latency_ms = (now - upstream.started) * 1000
        if upstream.settled:
            self._count(upstream)

    def _count(self, upstream: _Upstream) -> None:
        """Count a connection, its name settled: answered, or unanswered when it closes without an answer. One that
        sent nothing on (its site blacklisted, or every send failed) never reached the exit and counts no request."""
        hooks = self._hooks
        assert hooks is not None  # connections exist only once run set them
        upstream.counted = True
        if not upstream.forwarded:
            return
        latency_ms = upstream.latency_ms
        if latency_ms is None:
            hooks.count_connection(upstream.name, False, (self._clock() - upstream.started) * 1000)
        else:
            hooks.count_connection(upstream.name, True, latency_ms)

    def _open_upstream(self, port: int, relay: tuple[str, int]) -> _Upstream | None:
        """A new upstream socket for the client's source ``port``, with the first vendor association while no port has
        taken it, else room for one of its own, opened once a datagram of it is to leave. With ``MAX_UPSTREAMS`` it
        takes the place of the least recently used, once that carried nothing for ``UPSTREAM_REPLACE_SECONDS``. None,
        the datagram counted as dropped, while every port is busier, without room under the cap for its sockets, or when
        no socket could be made.
        """
        owner = self._owner
        now = self._clock()
        replaced: _Upstream | None = None
        if len(self._upstreams) >= MAX_UPSTREAMS:
            replaced = min(self._upstreams.values(), key=attrgetter("last_used"))
            if now - replaced.last_used < UPSTREAM_REPLACE_SECONDS:
                self._drop(DropReason.AT_CAPACITY)
                return None
        vendor = self._unused
        # The sockets of the port it replaces count as room.
        needed = (1 if vendor is not None else 2) - (0 if replaced is None else replaced.sockets)
        if not owner.has_room(needed):
            self._drop(DropReason.AT_CAPACITY)
            owner.warn_at_capacity()
            return None
        if replaced is not None:
            self._close_upstream(replaced)
        try:
            # Of the first vendor association's relay's family: the others open to the same vendor host.
            sock = owner.bound_socket("::" if ":" in relay[0] else "0.0.0.0", 0)
        except OSError:
            self._drop(DropReason.SOCKET)
            return None
        upstream = _Upstream(port, sock, now)
        self._upstreams[port] = upstream
        if vendor is not None:
            self._unused = None
            upstream.take(vendor)
        else:
            # Its own vendor association's control connection counts from here, so its open always has room.
            owner.take_socket()
            upstream.own_vendor = True
        client = self._client_side.transport
        assert client is not None  # its datagrams are what make upstream sockets
        owner.spawn(
            self._wrap(upstream, _VendorSide(self, upstream, client, (self.client_host, port)))
        )
        return upstream

    def _wait(
        self, upstream: _Upstream, data: bytes, length: int, naming: _Naming | None
    ) -> None:
        """Keep a client datagram while its port's own vendor association opens, starting the open unless it is under
        way; past ``VENDOR_DATAGRAMS`` drop it."""
        waiting = upstream.waiting
        if waiting is None:
            waiting = upstream.waiting = []
            upstream.task = self._owner.spawn(self._connect(upstream))
        if len(waiting) >= VENDOR_DATAGRAMS:
            self._drop(DropReason.VENDOR)
        else:
            waiting.append((data, length, naming))

    async def _connect(self, upstream: _Upstream) -> None:
        """Open ``upstream``'s own vendor association in the association's vendor session and send on what waited for
        it, then watch its control connection: the vendor closing it closes the port, whose next datagram opens another.
        A failed or slow open drops what waited, and the port's next datagram to leave tries again."""
        open_vendor = self._open_vendor
        assert open_vendor is not None  # upstream sockets are made only once run set it
        vendor: VendorAssociation | None = None
        try:
            async with asyncio.timeout(VENDOR_SECONDS):
                vendor = await open_vendor()
        except (ProxyError, ProxyConnectionError, OSError) as exc:
            logger.debug("UDP relay vendor association not opened", error=error_text(exc))
        except Exception as exc:
            logger.warning(
                "UDP relay vendor association failed", error=error_text(exc), exc_info=True
            )
        if vendor is None:
            upstream.task = None
            waiting, upstream.waiting = upstream.waiting, None
            if waiting:
                self._owner.dropped[DropReason.VENDOR] += len(waiting)
            return
        upstream.take(vendor)
        waiting, upstream.waiting = upstream.waiting or [], None
        for data, length, naming in waiting:
            if self.closed or upstream.closed:
                break
            self._send(upstream, data, length, naming)
        with contextlib.suppress(OSError):
            while await vendor.reader.read(CONTROL_READ_BYTES):
                pass
        upstream.task = None
        if not upstream.closed:
            logger.debug("UDP relay vendor association closed by the vendor", port=upstream.port)
            self._close_upstream(upstream)

    async def _wrap(self, upstream: _Upstream, side: _VendorSide) -> None:
        """Hand ``upstream``'s socket to a transport, which receives the relay's datagrams from now on."""
        if upstream.closed:
            return
        upstream.wrapping = True
        try:
            await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: side, sock=upstream.sock
            )
        except OSError as exc:
            logger.debug("UDP relay socket not wrapped", error=error_text(exc))
            upstream.wrapping = False
            if upstream.closed:
                # Closed while it was being wrapped, and counted closed then: only its socket is left to close.
                upstream.sock.close()
            else:
                self._close_upstream(upstream)

    def _close_upstream(self, upstream: _Upstream) -> None:
        self._retire(upstream)
        if self._upstreams.get(upstream.port) is upstream:
            del self._upstreams[upstream.port]

    def _retire(self, upstream: _Upstream) -> None:
        """Close a connection's socket and its own vendor association, dropping what waited, and count it if it was not
        yet; its bytes wait for the next flush."""
        if upstream.waiting:
            self._owner.dropped[DropReason.VENDOR] += len(upstream.waiting)
        self._release_vendor(upstream)
        if upstream.close():
            self._owner.socket_closed()
        if not upstream.settled:
            self._named(upstream, upstream.settle(None, NameSource.UNKNOWN))
        if not upstream.counted:
            self._count(upstream)
        if upstream.sent or upstream.received:
            _add(self._retired, upstream.name, upstream.sent, upstream.received)
            upstream.sent = upstream.received = 0

    def _release_vendor(self, upstream: _Upstream) -> None:
        """Close ``upstream``'s own vendor association, or stop opening it, its control connection counted closed; once.
        The first vendor association, which a port only borrows, stays open while the association lives: not handed
        on, so it hears from no other socket."""
        if not upstream.own_vendor:
            return
        upstream.own_vendor = False
        task, upstream.task = upstream.task, None
        if task is not None:
            # Cancelled while opening, the open aborts its own connection.
            task.cancel()
        if upstream.vendor is not None:
            upstream.vendor.close()
        self._owner.socket_closed()


class _Upstream:
    """One client source port, counted as one QUIC connection: its vendor association, the socket its datagrams and its
    lookups' queries reach that association's relay on and the relay's answers come back on, the site name it is
    counted under, what it counted since the last flush, and on a connector with a domain blacklist the QUIC connections
    judged on it.

    Made inside the datagram callback that first needs it and sent on at once with the first vendor association, so a
    QUIC Initial never waits unless a domain blacklist has it wait for its name; with a vendor association of its own,
    the datagrams the blacklist lets through wait while that opens. A transport takes the socket over once the event
    loop gets to it.
    """

    __slots__ = (
        "closed",
        "connections",
        "counted",
        "forwarded",
        "header_name",
        "last_used",
        "latency_ms",
        "name",
        "own_vendor",
        "port",
        "queries",
        "reader",
        "reads",
        "received",
        "relay",
        "sent",
        "settled",
        "sock",
        "started",
        "task",
        "transport",
        "vendor",
        "waiting",
        "wrapping",
    )

    def __init__(self, port: int, sock: socket.socket, now: float) -> None:
        # The client's source port it serves.
        self.port = port
        self.sock = sock
        # Its vendor association and where that one's relay takes datagrams, once it has one; whether that is its own,
        # counted for it from the start, closed with it and watched by ``task``, which opens it first; and the client
        # datagrams waiting while it opens, with their header lengths and what names the port, None while no open is
        # under way.
        self.vendor: VendorAssociation | None = None
        self.relay: tuple[str, int] | None = None
        self.own_vendor = False
        self.task: asyncio.Task[None] | None = None
        self.waiting: list[tuple[bytes, int, _Naming | None]] | None = None
        # The lookups asked from its socket and not yet answered, by query ID: the name asked and where its first global
        # unicast address goes.
        self.queries: dict[int, tuple[str, asyncio.Future[bytes | None]]] | None = None
        # When its first datagram came, and when it last carried one.
        self.started = now
        self.last_used = now
        self.transport: asyncio.DatagramTransport | None = None
        # Whether a transport is being made for the socket, which then owns it.
        self.wrapping = False
        self.closed = False
        # Its site name once settled (None for none), and the header bytes it was read from when a header named it;
        # the reader of its ClientHello and the datagrams read, meanwhile. On a connector with a domain blacklist the
        # name is its first judged connection's, then that of the first whose datagram reached the vendor.
        self.name: str | None = None
        self.header_name: bytes | None = None
        self.settled = False
        self.reader: QuicNameReader | None = None
        self.reads = 0
        # Milliseconds from its first datagram to its first answer, once answered, whether a datagram of it reached the
        # vendor, and whether it was counted.
        self.latency_ms: float | None = None
        self.forwarded = False
        self.counted = False
        # The QUIC connections a domain blacklist judged on it, by their keys, at most MAX_CONNECTIONS.
        self.connections: dict[bytes, _Connection] = {}
        # Payload bytes sent and received since they were last handed over.
        self.sent = 0
        self.received = 0

    def read_name(self, data: bytes, length: int) -> NameSource | None:
        """Read the site name from a client datagram whose header is ``length`` bytes; where it came from once it settles.

        A header naming a site gives it at once. Otherwise the ClientHello is read from the payloads of the first
        ``NAME_DATAGRAMS`` datagrams, and a reader that gave up or ran out settles on no name.
        """
        if data[3] == AddressType.DOMAIN:
            raw = data[5 : length - 2]
            name = clean_hostname(raw.decode("latin-1"))
            if name is not None:
                self.header_name = raw
                return self.settle(name, NameSource.HEADER)
        reader = self.reader
        if reader is None:
            reader = self.reader = QuicNameReader()
        reader.feed(data[length:])
        self.reads += 1
        if reader.done:
            return self.settle(
                reader.name, NameSource.HANDSHAKE if reader.name else NameSource.UNKNOWN
            )
        if self.reads >= NAME_DATAGRAMS:
            return self.settle(None, NameSource.UNKNOWN)
        return None

    def settle(self, name: str | None, source: NameSource) -> NameSource:
        """Take ``name`` for good and stop reading; ``source`` is passed back."""
        self.name, self.settled, self.reader = name, True, None
        return source

    def keep(self, connection: _Connection) -> _Connection:
        """Take ``connection`` in and pass it back. Past ``MAX_CONNECTIONS`` the least recently used is dropped with what
        waits for its name, which an upstream close drops too."""
        connections = self.connections
        if len(connections) >= MAX_CONNECTIONS:
            oldest = min(connections.values(), key=attrgetter("last_used"))
            del connections[oldest.key]
            oldest.stop_waiting()
        connections[connection.key] = connection
        return connection

    def forget(self, now: float) -> None:
        """Drop the connections none of whose packets came for ``CONNECTION_IDLE_SECONDS``."""
        for key, connection in list(self.connections.items()):
            if now - connection.last_used >= CONNECTION_IDLE_SECONDS:
                del self.connections[key]
                connection.stop_waiting()

    @property
    def sockets(self) -> int:
        """The sockets the relay counts for it: its own, and its own vendor association's control connection."""
        return 2 if self.own_vendor else 1

    def take(self, vendor: VendorAssociation) -> None:
        """Send to ``vendor``'s relay from now on."""
        self.vendor, self.relay = vendor, vendor.relay

    def send(self, data: bytes) -> DropReason | None:
        """Send ``data`` to the relay; why it was dropped instead, if it was."""
        relay = self.relay
        assert relay is not None  # datagrams are sent only once its vendor association is open
        transport = self.transport
        if transport is not None:
            # asyncio's and uvloop's datagram transports both report it; typeshed leaves it out.
            if transport.get_write_buffer_size() > WRITE_PRESSURE_BYTES:  # type: ignore[attr-defined]
                return DropReason.WRITE_PRESSURE
            transport.sendto(data, relay)
            return None
        try:
            self.sock.sendto(data, relay)
        except BlockingIOError:
            return DropReason.WRITE_PRESSURE
        except OSError:
            return DropReason.SOCKET
        return None

    def ask(self, name: str, answer: asyncio.Future[bytes | None]) -> int:
        """Note a lookup of ``name`` to be asked from this socket, its first global unicast address to go to ``answer``
        (None for none, or once the socket closes); the query ID to ask it under."""
        queries = self.queries
        if queries is None:
            queries = self.queries = {}
        query_id = secrets.randbits(16)
        while query_id in queries:
            query_id = secrets.randbits(16)
        queries[query_id] = (name, answer)
        return query_id

    def send_query(self, query: bytes) -> None:
        """Send a lookup's query to the relay, unless the socket closed meanwhile."""
        if not self.closed:
            self.send(query)

    def answered(self, message: bytes) -> bool:
        """Settle the lookup a DNS message from the resolver answers, by its query ID and question; whether it answered
        one asked from this socket and still waiting."""
        queries = self.queries
        if not queries or len(message) < 2:
            return False
        query_id = int.from_bytes(message[:2], "big")
        query = queries.get(query_id)
        if query is None:
            return False
        name, answer = query
        addresses = a_answers(message, name, query_id)
        if addresses is None:
            return False
        del queries[query_id]
        if not answer.done():
            answer.set_result(next((address for address in addresses if _global(address)), None))
        return True

    def drop_query(self, query_id: int) -> None:
        """Forget a lookup that ended: a later answer to it is a late one."""
        if self.queries is not None:
            self.queries.pop(query_id, None)

    def wrapped(self, transport: asyncio.DatagramTransport) -> None:
        """Take the transport made for the socket, or close it when the socket was closed meanwhile."""
        if self.closed:
            transport.close()
        else:
            self.transport = transport

    def close(self) -> bool:
        """Close the socket, through its transport once it has one, drop what waited for a connection's name or for the
        vendor association, and end the lookups asked from it without an address; a transport still being made is closed
        as it arrives. True the first time, when the socket counts as closed."""
        if self.closed:
            return False
        self.closed = True
        self.waiting = None
        if self.queries:
            for _, answer in self.queries.values():
                if not answer.done():
                    answer.set_result(None)
            self.queries.clear()
        for connection in self.connections.values():
            connection.stop_waiting()
        self.connections.clear()
        if self.transport is not None:
            self.transport.close()
        elif not self.wrapping:
            self.sock.close()
        return True


class _Connection:
    """One QUIC connection a domain blacklist judges, keyed by the address its datagrams go to and the Destination
    Connection ID a client keeps until its server answers (RFC 9000 section 7.2), as a blocked one's never does: the
    site name it is judged by, read while its first datagrams wait, and the refusals it was answered with.

    A connection whose header names its site is judged per datagram by that name and keeps only its refusals here.
    """

    __slots__ = (
        "key",
        "last_used",
        "name",
        "reader",
        "reads",
        "refusals",
        "settled",
        "source",
        "timer",
        "waiting",
    )

    def __init__(self, key: bytes, now: float, reader: QuicNameReader | None) -> None:
        self.key = key
        # When its last Initial or 0-RTT packet came.
        self.last_used = now
        # Its site name once settled (None for none) and where it came from; the reader of its ClientHello and the
        # datagrams read, meanwhile.
        self.name: str | None = None
        self.source = NameSource.UNKNOWN
        self.settled = reader is None
        self.reader = reader
        self.reads = 0
        # The datagrams waiting for its name, with their header lengths, and the timer that ends the wait.
        self.waiting: list[tuple[bytes, int]] | None = None
        self.timer: asyncio.TimerHandle | None = None
        # Its Initial packets the domain blacklist dropped that were answered with a refusal.
        self.refusals = 0

    def read(self, payload: bytes) -> None:
        """Read the site name from the QUIC bytes of one of its datagrams, settling once the reader is done or
        ``NAME_DATAGRAMS`` were read."""
        reader = self.reader
        assert reader is not None  # read only until settled
        reader.feed(payload)
        self.reads += 1
        if reader.done:
            self.settle(reader.name, NameSource.HANDSHAKE if reader.name else NameSource.UNKNOWN)
        elif self.reads >= NAME_DATAGRAMS:
            self.settle(None, NameSource.UNKNOWN)

    def settle(self, name: str | None, source: NameSource) -> None:
        """Take ``name`` for good and stop reading."""
        self.name, self.source, self.settled, self.reader = name, source, True, None

    def stop_waiting(self) -> list[tuple[bytes, int]]:
        """End the wait for the name: the datagrams that waited, in order."""
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        waiting, self.waiting = self.waiting, None
        return waiting or []


class _Pin:
    """One site name's lookup for an association: the datagrams waiting while it is under way, then the header start
    its datagrams leave under, None for by name."""

    __slots__ = ("prefix", "task", "waiting")

    def __init__(self) -> None:
        self.prefix: bytes | None = None
        # The datagrams waiting, with their connections, header lengths and what names their port; None once settled.
        self.waiting: list[tuple[_Upstream, bytes, int, _Naming | None]] | None = []
        self.task: asyncio.Task[None] | None = None

    def settle(self, address: bytes | None) -> list[tuple[_Upstream, bytes, int, _Naming | None]]:
        """Take ``address`` (four bytes) for the name, None to go by name; the datagrams that waited, in order."""
        self.prefix = None if address is None else _PINNED_PREFIX + address
        waiting, self.waiting, self.task = self.waiting, None, None
        return waiting or []


class _ClientSide(asyncio.DatagramProtocol):
    """The client-facing socket: the client's datagrams, checked and sent on to the vendor's relay."""

    def __init__(self, association: UdpAssociation) -> None:
        self._association = association
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.DatagramTransport, transport)
        if self._association.closed:
            # Closed while the socket was being made.
            transport.close()

    def datagram_received(self, data: bytes, addr: _Address) -> None:
        association = self._association
        relay = association._relay
        port = addr[1]
        if (
            relay is None
            or addr[0] != association.client_host
            or (association.client_port and port != association.client_port)
        ):
            association._drop(DropReason.SOURCE)
            return
        length = header_length(data)
        if length is None or data[0] or data[1] or data[2]:
            association._drop(DropReason.HEADER)
            return
        if data[length - 2 : length] != _QUIC_PORT_BYTES:
            association._drop(DropReason.PORT)
            return
        upstream = association._upstreams.get(port)
        if upstream is None:
            upstream = association._open_upstream(port, relay)
            if upstream is None:
                return
        hooks = association._hooks
        assert hooks is not None  # set with the relay's address
        if hooks.filters_names():
            association._filter(upstream, data, length)
            return
        if not upstream.settled:
            association._read_name(upstream, data, length)
        association._send(upstream, data, length)


class _VendorSide(asyncio.DatagramProtocol):
    """One upstream socket's receiving side: the vendor relay's datagrams, checked and sent back to the client's source port."""

    def __init__(
        self,
        association: UdpAssociation,
        upstream: _Upstream,
        client: asyncio.DatagramTransport,
        client_address: tuple[str, int],
    ) -> None:
        self._association = association
        self._upstream = upstream
        self._client = client
        self._client_address = client_address

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._upstream.wrapped(cast(asyncio.DatagramTransport, transport))

    def datagram_received(self, data: bytes, addr: _Address) -> None:
        association = self._association
        upstream = self._upstream
        relay = upstream.relay
        if relay is None or addr[0] != relay[0]:
            association._drop(DropReason.SOURCE)
            return
        length = header_length(data)
        if length is None or data[0] or data[1] or data[2]:
            association._drop(DropReason.HEADER)
            return
        if data[length - 2 : length] != _QUIC_PORT_BYTES:
            # The resolver answering a lookup asked from this socket, which is neither relayed nor metered; anything
            # else is not from a QUIC server: a lookup's late answer, say.
            if not (data.startswith(_RESOLVER_HEADER) and upstream.answered(data[length:])):
                association._drop(DropReason.REPLY_PORT)
            return
        client = self._client
        if client.get_write_buffer_size() > WRITE_PRESSURE_BYTES:  # type: ignore[attr-defined]
            association._drop(DropReason.WRITE_PRESSURE)
            return
        client.sendto(data, self._client_address)
        now = association._clock()
        upstream.last_used = now
        if upstream.latency_ms is None:
            association._answered(upstream, now)
        size = len(data) - length
        upstream.received += size
        association._received_datagrams += 1
        association._unflushed += size
        if association._unflushed >= FLUSH_BYTES:
            association._flush()


def _global(address: bytes) -> bool:
    """Whether the four bytes ``address`` are a global unicast IPv4 address."""
    ip = ipaddress.IPv4Address(address)
    return ip.is_global and not ip.is_multicast


def _add(counts: SiteCounts, name: str | None, sent: int, received: int) -> None:
    """Add ``sent`` and ``received`` bytes to ``name``'s counts."""
    held = counts.get(name)
    counts[name] = (sent, received) if held is None else (held[0] + sent, held[1] + received)


def _rmem_max() -> int | None:
    """The largest receive buffer an unprivileged socket may ask for (Linux's net.core.rmem_max); None where unknown."""
    try:
        return int(RMEM_MAX_PATH.read_text())
    except (OSError, ValueError):
        return None


def raise_open_file_limit() -> int:
    """Raise the process's soft open-file limit to its hard one, as Go programs do, keeping it on failure; the soft limit
    in force after, ``resource.RLIM_INFINITY`` for none."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft == hard:
        return soft
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    except (ValueError, OSError) as exc:
        logger.debug("Open-file limit not raised", soft=soft, hard=hard, error=error_text(exc))
        return soft
    return hard


def rcvbuf_errors() -> int | None:
    """UDP datagrams the kernel dropped since boot for a full socket receive buffer, in this network namespace (the pod's
    on Kubernetes): Linux's ``Udp: RcvbufErrors``. None where unknown."""
    try:
        rows = [
            line.split() for line in SNMP_PATH.read_text().splitlines() if line.startswith("Udp:")
        ]
        names, values = rows[0], rows[1]
        return int(values[names.index("RcvbufErrors")])
    except (OSError, ValueError, IndexError):
        return None

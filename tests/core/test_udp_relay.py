# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The gateway's UDP relay: datagrams both ways between a client and a vendor's relay, the checks that drop them, the
sockets it keeps and closes, how it meters, and what ends an association.

Real loopback sockets throughout: UDP peers stand in for the client and the vendor's relay, and a TCP pair for the
vendor's control connection. Time-based behaviour runs on a test clock, with sweeps called by hand.
"""

import asyncio
import errno
import re
import resource
import socket
import ssl
import struct
from collections import Counter
from collections.abc import AsyncIterator, Callable, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self, cast

import httpx
import pytest
import structlog
from aioquic.buffer import Buffer, encode_uint_var
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from aioquic.quic.events import ConnectionTerminated, HandshakeCompleted
from aioquic.quic.packet import (
    QuicErrorCode,
    QuicPacketType,
    QuicProtocolVersion,
    encode_long_header_first_byte,
    encode_quic_retry,
    pull_quic_header,
)

from api.core import dns_query, socks5, udp_relay
from api.core.quic_refusal import REASON
from api.core.udp_relay import (
    CONNECTION_IDLE_SECONDS,
    FLUSH_BYTES,
    LOOKUP_DATAGRAMS,
    MAX_CONNECTIONS,
    MAX_LOOKUPS,
    MAX_SOCKETS,
    MAX_UPSTREAMS,
    NAME_DATAGRAMS,
    NAME_WAIT_SECONDS,
    PORT_REST_SECONDS,
    REFUSALS,
    RESOLVER,
    UPSTREAM_IDLE_SECONDS,
    UPSTREAM_REPLACE_SECONDS,
    VENDOR_DATAGRAMS,
    AssociateRefusal,
    AssociationEnd,
    Direction,
    DropReason,
    LookupResult,
    NameSource,
    RelayOffError,
    RelayUnavailableError,
    SiteCounts,
    UdpAssociation,
    UdpRelay,
    UdpRelayOff,
    raise_open_file_limit,
)
from api.core.vendor_udp import SocksRefusedError, VendorAssociation
from api.geo.relay_echo import RelayEchoClient
from tests.geo.test_echo import write_certificate

LOCAL = "127.0.0.1"
# Where the client's datagrams say they go: never contacted, only carried in the header.
GOOGLE = ("142.250.70.78", 443)
# The site a real client's ClientHello asks for in these tests, and the address a client datagram comes from when a
# test calls the client-facing callback itself.
SITE = "www.google.com.au"
CLIENT = (LOCAL, 50000)
# Another source port of the same client.
OTHER_CLIENT = (LOCAL, 50001)
# The server address a real aioquic client is told it connects to, and the client address its server is told it hears.
SERVER = ("192.0.2.1", 443)
CLIENT_ADDRESS = ("198.51.100.1", 50000)
# What the relay warns at its socket cap.
AT_CAPACITY_WARNING = (
    "UDP relay at its socket cap: new UDP ASSOCIATEs are refused and new QUIC connections dropped"
)
# The header the relay's lookups of site names go to the vendor's relay under, and the address the test resolver gives
# a name it pins.
RESOLVER_HEADER = socks5.udp_header(*RESOLVER)
PINNED = "142.250.70.100"
# What it warns at start when the open-file limit lowers its cap.
LOWERED_WARNING = (
    "UDP relay socket cap lowered to half the open-file limit: a higher container open-file limit "
    "(ulimits nofile in compose) raises it"
)


class Clock:
    """Monotonic seconds the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Hooks:
    """The request's side of an association: records each flush, QUIC connection counted and hold, says whether it may
    go on, and blocks the site names in ``blacklist`` (no domain filter while None)."""

    def __init__(self) -> None:
        self.flushes: list[SiteCounts] = []
        self.connections: list[tuple[str | None, bool, float]] = []
        self.holds = 0
        self.allowed = True
        self.udp = True
        self.blacklist: set[str] | None = None

    def flush(self, counts: SiteCounts) -> bool:
        self.flushes.append(dict(counts))
        return self.allowed

    def count_connection(self, name: str | None, answered: bool, latency_ms: float) -> None:
        self.connections.append((name, answered, latency_ms))

    def filters_names(self) -> bool:
        return self.blacklist is not None

    def allows(self, name: str) -> bool:
        return self.blacklist is None or name not in self.blacklist

    def takes_udp(self) -> bool:
        return self.udp

    def hold(self) -> None:
        self.holds += 1


class Peer(asyncio.DatagramProtocol):
    """A UDP socket on loopback that keeps what it receives: a client, or the vendor's relay."""

    def __init__(self) -> None:
        self.received: asyncio.Queue[tuple[bytes, tuple[str, int]]] = asyncio.Queue()
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # type: ignore[override]
        self.received.put_nowait((data, addr))

    @property
    def address(self) -> tuple[str, int]:
        assert self.transport is not None
        host, port = self.transport.get_extra_info("sockname")[:2]
        return host, port

    def send(self, data: bytes, to: tuple[str, int]) -> None:
        assert self.transport is not None
        self.transport.sendto(data, to)

    async def next(self) -> tuple[bytes, tuple[str, int]]:
        return await asyncio.wait_for(self.received.get(), 5)


class VendorRelay(Peer):
    """The vendor's relay, answering the gateway socket each answered datagram came from: keeps the datagrams it
    receives, but answers the relay's lookups of site names at the resolver itself, with the address ``names`` gives a
    name (or its addresses, in order), or no such name.

    ``lookups`` lists the names asked for, a query sent again among them, and ``queried_from`` the gateway socket each
    came from; ``sources`` lists every gateway socket it heard from. While ``silent`` it never answers; while ``held``
    is a list, its answers wait there until :meth:`release`.
    """

    def __init__(self) -> None:
        super().__init__()
        self.names: dict[str, str | list[str]] = {}
        self.lookups: list[str] = []
        self.queried_from: list[tuple[str, int]] = []
        self.sources: list[tuple[str, int]] = []
        self.silent = False
        self.held: list[tuple[bytes, tuple[str, int]]] | None = None

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # type: ignore[override]
        if addr not in self.sources:
            self.sources.append(addr)
        if not data.startswith(RESOLVER_HEADER):
            super().datagram_received(data, addr)
            return
        query = data[len(RESOLVER_HEADER) :]
        name = _query_name(query)
        self.lookups.append(name)
        self.queried_from.append(addr)
        if self.silent:
            return
        answer = RESOLVER_HEADER + dns_answer(query, self.names.get(name))
        if self.held is not None:
            self.held.append((answer, addr))
        else:
            self.send(answer, addr)

    def release(self) -> None:
        """Send the answers held, and answer at once from now on."""
        held, self.held = self.held or [], None
        for answer, addr in held:
            self.send(answer, addr)


class LatestSourceRelay(VendorRelay):
    """A vendor's relay that sends every datagram to the gateway socket it last heard from, whatever it answers, as
    some vendors' relays do."""

    def __init__(self) -> None:
        super().__init__()
        self.latest: tuple[str, int] | None = None

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.latest = addr
        super().datagram_received(data, addr)

    def send(self, data: bytes, to: tuple[str, int]) -> None:
        assert self.latest is not None
        super().send(data, self.latest)


class CopyingRelay(VendorRelay):
    """A vendor's relay that sends a copy of every datagram to each gateway socket it heard from, whatever it answers,
    as some vendors' relays do."""

    def send(self, data: bytes, to: tuple[str, int]) -> None:
        for source in self.sources:
            super().send(data, source)


# The ways a vendor's relay picks the gateway socket an answer goes to.
REPLY_BEHAVIOURS = pytest.mark.parametrize(
    "kind", [VendorRelay, LatestSourceRelay, CopyingRelay], ids=["per_source", "last_sender", "copy_to_all"]
)


def _query_name(query: bytes) -> str:
    """The name a DNS query asks for."""
    labels, offset = [], 12
    while query[offset]:
        labels.append(query[offset + 1 : offset + 1 + query[offset]].decode())
        offset += 1 + query[offset]
    return ".".join(labels)


def dns_answer(query: bytes, address: str | list[str] | None) -> bytes:
    """A resolver's response to ``query``: an A record for ``address`` (or one for each address, in order) after a
    CNAME, or no such name when None."""
    question = query[12:]
    if address is None:
        return query[:2] + b"\x81\x83" + struct.pack("!HHHH", 1, 0, 0, 0) + question
    addresses = [address] if isinstance(address, str) else address
    alias = b"\x05alias\xc0\x0c"
    cname = b"\xc0\x0c" + struct.pack("!HHIH", 5, 1, 60, len(alias)) + alias
    records = b"".join(
        b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + socket.inet_aton(ip) for ip in addresses
    )
    return (
        query[:2]
        + b"\x81\x80"
        + struct.pack("!HHHH", 1, 1 + len(addresses), 0, 0)
        + question
        + cname
        + records
    )


@dataclass
class VendorEnd:
    """One vendor association a running association holds, as the vendor sees it."""

    relay: VendorRelay
    # The vendor's end of its control connection: closing the writer closes it from the vendor's side; the reader sees
    # the gateway close it.
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    # The association as the gateway holds it.
    association: VendorAssociation

    async def closed_by_the_gateway(self) -> bool:
        return await asyncio.wait_for(self.reader.read(), 5) == b""


class FakeVendor:
    """The vendor's SOCKS5 port, as a running association's opener reaches it: every vendor association it opens, the
    association's first among them, gets a relay of ``kind`` of its own, or with ``shared`` the first one's, as a vendor
    relaying every association on one socket does.

    Every relay answers lookups from the one ``names``. While ``gate`` is set an open waits for it; ``refusal`` then
    fails the open. ``opened`` counts the opens the relay asked for.
    """

    def __init__(
        self, harness: "Harness", kind: Callable[[], VendorRelay], *, shared: bool
    ) -> None:
        self._harness = harness
        self._kind = kind
        self._shared = shared
        self.names: dict[str, str | list[str]] = {}
        self.ends: list[VendorEnd] = []
        self.gate: asyncio.Event | None = None
        self.refusal: Exception | None = None
        self.opened = 0

    async def open(self) -> VendorAssociation:
        """Another vendor association, as the relay's opener gives it."""
        self.opened += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.refusal is not None:
            raise self.refusal
        return (await self.end()).association

    async def end(self, relay_address: tuple[str, int] | None = None) -> VendorEnd:
        """A vendor association, its relay taking datagrams at ``relay_address`` when given."""
        if self._shared and self.ends:
            relay = self.ends[0].relay
        else:
            relay = await self._harness.peer(self._kind)
            relay.names = self.names
        reader, writer, vendor_reader, vendor_writer = await self._harness.control()
        end = VendorEnd(
            relay,
            vendor_reader,
            vendor_writer,
            VendorAssociation(reader, writer, relay_address or relay.address),
        )
        self.ends.append(end)
        return end


@dataclass
class Running:
    """An association relaying, with every end of it the test can reach."""

    association: UdpAssociation
    hooks: Hooks
    vendor: FakeVendor
    # The client's control connection, ended with feed_eof.
    client_control: asyncio.StreamReader
    task: asyncio.Task[AssociationEnd]

    @property
    def address(self) -> tuple[str, int]:
        """Where the client sends its datagrams."""
        return LOCAL, self.association.port

    @property
    def vendor_relay(self) -> VendorRelay:
        """The relay of the vendor association the association was set up with."""
        return self.vendor.ends[0].relay

    @property
    def vendor_reader(self) -> asyncio.StreamReader:
        return self.vendor.ends[0].reader

    @property
    def vendor_writer(self) -> asyncio.StreamWriter:
        """Closing it ends the association."""
        return self.vendor.ends[0].writer


class Harness:
    """Makes peers and running associations on one relay, and closes whatever is left at the end."""

    def __init__(self, relay: UdpRelay) -> None:
        self.relay = relay
        self._transports: list[asyncio.BaseTransport] = []
        self._writers: list[asyncio.StreamWriter] = []

    async def peer[P: Peer](self, kind: Callable[[], P] = Peer) -> P:  # type: ignore[assignment]
        transport, peer = await asyncio.get_running_loop().create_datagram_endpoint(
            kind, local_addr=(LOCAL, 0)
        )
        self._transports.append(transport)
        return peer

    async def control(
        self,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, asyncio.StreamReader, asyncio.StreamWriter]:
        """A TCP pair on loopback: the gateway's end of a control connection, then the vendor's."""
        accepted: asyncio.Queue[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = asyncio.Queue()
        server = await asyncio.start_server(lambda r, w: accepted.put_nowait((r, w)), LOCAL, 0)
        reader, writer = await asyncio.open_connection(LOCAL, server.sockets[0].getsockname()[1])
        vendor_reader, vendor_writer = await accepted.get()
        server.close()
        self._writers += [writer, vendor_writer]
        return reader, writer, vendor_reader, vendor_writer

    async def running(
        self,
        *,
        client_host: str = LOCAL,
        client_port: int = 0,
        relay_address: tuple[str, int] | None = None,
        vendor_kind: Callable[[], VendorRelay] = VendorRelay,
        shared: bool = True,
        echoed: bool = False,
    ) -> Running:
        association = await self.relay.associate(LOCAL, client_host, client_port)
        vendor = FakeVendor(self, vendor_kind, shared=shared)
        first = await vendor.end(relay_address)
        hooks = Hooks()
        client_control = asyncio.StreamReader()
        task = asyncio.create_task(
            association.run(client_control, first.association, vendor.open, hooks, echoed=echoed)
        )
        await asyncio.sleep(0)
        return Running(association, hooks, vendor, client_control, task)

    async def close(self) -> None:
        await self.relay.stop()
        for transport in self._transports:
            transport.close()
        for writer in self._writers:
            writer.close()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def harness(clock: Clock) -> AsyncIterator[Harness]:
    made = Harness(UdpRelay(clock=clock))
    yield made
    await made.close()


@pytest.fixture
def server_configuration(tmp_path: Path) -> QuicConfiguration:
    """A QUIC server's configuration with a self-signed certificate, which the tests' clients do not check."""
    certificate, key = write_certificate(tmp_path)
    configuration = QuicConfiguration(is_client=False, alpn_protocols=["h3"])
    configuration.load_cert_chain(certificate, key)
    return configuration


def _by_name(running: Running, *headers: str) -> None:
    """Settle the lookups of the site names ``headers`` carry as by name, so their datagrams leave at once, unchanged,
    for tests that hand datagrams to the relay's callback themselves."""
    for header in headers:
        pin = udp_relay._Pin()
        pin.settle(None)
        running.association._pins[header.encode()] = pin


def _datagram(payload: bytes, host: str = GOOGLE[0], port: int = GOOGLE[1]) -> bytes:
    """A SOCKS5 UDP datagram carrying ``payload`` to ``host:port``."""
    return socks5.udp_header(host, port) + payload


def _client(
    server_name: str | None = SITE, cid: bytes | None = None
) -> tuple[QuicConnection, list[bytes]]:
    """A real aioquic client and the first datagrams it sends, its Initial packets with the ClientHello asking for
    ``server_name``, to the Destination Connection ID ``cid`` when given; it trusts any server certificate."""
    connection = QuicConnection(
        configuration=QuicConfiguration(
            is_client=True,
            server_name=server_name,
            alpn_protocols=["h3"],
            verify_mode=ssl.CERT_NONE,
        )
    )
    if cid is not None:
        # aioquic picks the ID at random as it is made; set before connect, its Initial keys come from this one.
        connection._peer_cid.cid = cid
    connection.connect(SERVER, now=0.0)
    return connection, [data for data, _ in connection.datagrams_to_send(now=0.0)]


def _cid(payload: bytes) -> bytes:
    """The Destination Connection ID of the long-header QUIC packet ``payload`` starts with."""
    return pull_quic_header(Buffer(data=payload)).destination_cid


@dataclass
class Handshake:
    """A real aioquic client's datagrams to a real aioquic server, flight by flight."""

    client: QuicConnection
    # Its Initial packets with the ClientHello.
    opening: list[bytes]
    # After a Retry: the ClientHello again, to the ID the Retry gave and under keys from it.
    retried: list[bytes]
    # After the server's first answer: its Initial packets to the server's ID under the keys of the ID it first sent to,
    # the second with a Handshake and a 1-RTT packet after it.
    answered: list[bytes]


def _handshake(
    configuration: QuicConfiguration, server_name: str, *, retry: bool = False
) -> Handshake:
    """A client asking for ``server_name`` and a server with ``configuration`` up to the client's answer to the server's
    first flight, after a Retry the server sends first when ``retry``."""
    client, opening = _client(server_name)
    first = pull_quic_header(Buffer(data=opening[0]))
    retried: list[bytes] = []
    retry_cid: bytes | None = None
    if retry:
        retry_cid = bytes(range(20, 28))
        retry_packet = encode_quic_retry(
            version=first.version or 0,
            source_cid=retry_cid,
            destination_cid=first.source_cid,
            original_destination_cid=first.destination_cid,
            retry_token=b"token",
        )
        client.receive_datagram(retry_packet, SERVER, now=0.01)
        retried = [data for data, _ in client.datagrams_to_send(now=0.01)]
    server = QuicConnection(
        configuration=configuration,
        original_destination_connection_id=first.destination_cid,
        retry_source_connection_id=retry_cid,
    )
    for datagram in retried or opening:
        server.receive_datagram(datagram, CLIENT_ADDRESS, now=0.02)
    answered: list[bytes] = []
    for datagram, _ in server.datagrams_to_send(now=0.02):
        client.receive_datagram(datagram, SERVER, now=0.03)
        answered += [data for data, _ in client.datagrams_to_send(now=0.03)]
    return Handshake(client, opening, retried, answered)


def _waiting(running: Running, port: int = CLIENT[1]) -> list[bytes]:
    """The datagrams waiting for a connection's name on the client source ``port``, connection by connection."""
    upstream = running.association._upstreams[port]
    return [
        data for connection in upstream.connections.values() for data, _ in connection.waiting or []
    ]


def _client_hello(server_name: str = SITE) -> list[bytes]:
    """The first datagrams a real aioquic client sends: its post-quantum ClientHello asking for ``server_name`` takes two."""
    _, datagrams = _client(server_name)
    assert len(datagrams) == 2
    return datagrams


def _refuses(connection: QuicConnection, packet: bytes) -> bool:
    """Whether ``packet`` closes ``connection``, a client that has sent only its Initial packets, as a server refusing
    the connection does."""
    connection.receive_datagram(packet, SERVER, now=0.01)
    timer = connection.get_timer()
    if timer is not None:
        # aioquic reports the close once the draining period ends.
        connection.handle_timer(now=timer)
    event = connection.next_event()
    return (
        isinstance(event, ConnectionTerminated)
        and event.error_code == QuicErrorCode.CONNECTION_REFUSED
    )


def _zero_rtt(fill: int = 0, cid: bytes = bytes(range(8))) -> bytes:
    """A QUIC 0-RTT packet to ``cid``, early data that carries no part of a ClientHello; ``fill`` tells packets apart."""
    version = QuicProtocolVersion.VERSION_1
    header = bytes(
        [encode_long_header_first_byte(version, QuicPacketType.ZERO_RTT, 1)]
    ) + version.to_bytes(4)
    header += bytes([len(cid)]) + cid + bytes([len(cid)]) + cid + encode_uint_var(40)
    return header + bytes([fill + 1]) * 40


async def until(condition: Callable[[], bool]) -> None:
    """Let the event loop run until ``condition`` holds."""
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


def _warnings(logs: list[MutableMapping[str, Any]]) -> list[MutableMapping[str, Any]]:
    """The warnings among captured log entries."""
    return [entry for entry in logs if entry["log_level"] == "warning"]


def _bindable(port: int) -> bool:
    """Whether a UDP socket can be bound on the loopback ``port`` now."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.bind((LOCAL, port))
        except OSError:
            return False
    return True


def _free_port_range(size: int) -> tuple[int, int]:
    """The first and last of ``size`` consecutive loopback UDP ports nothing holds now."""
    for first in range(47000, 61000, 97):
        if all(_bindable(port) for port in range(first, first + size)):
            return first, first + size - 1
    raise RuntimeError("No free UDP port range on loopback")


class TestRelaying:
    @pytest.mark.parametrize("host", [GOOGLE[0], "2607:f8b0:4004:c1b::64", "www.google.com"])
    async def test_a_datagram_reaches_the_vendor_unchanged_and_its_answer_comes_back(
        self, harness: Harness, host: str
    ) -> None:
        running = await harness.running()
        client = await harness.peer()

        client.send(_datagram(b"initial", host), running.address)
        data, upstream = await running.vendor_relay.next()
        running.vendor_relay.send(_datagram(b"answer", host), upstream)

        assert data == _datagram(b"initial", host)
        assert await client.next() == (_datagram(b"answer", host), running.address)

    async def test_the_first_datagram_from_a_new_source_port_leaves_before_the_loop_turns(
        self, harness: Harness
    ) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as vendor_relay:
            vendor_relay.bind((LOCAL, 0))
            vendor_relay.settimeout(5)
            running = await harness.running(relay_address=vendor_relay.getsockname())
            client_side = running.association._client_side

            # Called as the event loop calls it; a blocking read then gives the loop no turn.
            client_side.datagram_received(_datagram(b"initial"), (LOCAL, 50000))

            assert vendor_relay.recvfrom(2048)[0] == _datagram(b"initial")
            assert running.association._upstreams[50000].transport is None
            await until(lambda: running.association._upstreams[50000].transport is not None)

    async def test_each_client_source_port_has_its_own_upstream_socket(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        first, second = await harness.peer(), await harness.peer()
        seen: list[tuple[str, int]] = []

        for client in (first, second, first, second):
            client.send(_datagram(b"x"), running.address)
            seen.append((await running.vendor_relay.next())[1])

        assert seen[0] == seen[2]
        assert seen[1] == seen[3]
        assert seen[0] != seen[1]
        for upstream, client in ((seen[0], first), (seen[1], second)):
            running.vendor_relay.send(_datagram(b"answer"), upstream)
            assert (await client.next())[0] == _datagram(b"answer")

    async def test_datagrams_before_relaying_begins_are_dropped(self, harness: Harness) -> None:
        association = await harness.relay.associate(LOCAL, LOCAL)
        client = await harness.peer()

        client.send(_datagram(b"x"), (LOCAL, association.port))

        await until(lambda: harness.relay.dropped[DropReason.SOURCE] == 1)


class TestDrops:
    @pytest.mark.parametrize(
        ("datagram", "reason"),
        [
            (b"\x00\x00\x00\x02" + bytes(6) + b"x", DropReason.HEADER),
            (_datagram(b"")[:8], DropReason.HEADER),
            (_datagram(b"", "www.google.com")[:12], DropReason.HEADER),
            (b"\x00\x00\x01" + _datagram(b"x")[3:], DropReason.HEADER),
            (b"\x00\x01\x00" + _datagram(b"x")[3:], DropReason.HEADER),
            (_datagram(b"x", GOOGLE[0], 80), DropReason.PORT),
            (_datagram(b"x", GOOGLE[0], 53), DropReason.PORT),
        ],
        ids=[
            "unknown address type",
            "short header",
            "short name",
            "frag",
            "rsv",
            "port 80",
            "port 53",
        ],
    )
    async def test_a_datagram_from_the_client_that_fails_a_check(
        self, harness: Harness, datagram: bytes, reason: DropReason
    ) -> None:
        running = await harness.running()
        client = await harness.peer()

        client.send(datagram, running.address)
        client.send(_datagram(b"good"), running.address)

        assert (await running.vendor_relay.next())[0] == _datagram(b"good")
        assert harness.relay.dropped == {reason: 1}

    async def test_a_datagram_from_another_ip_than_the_clients(self, harness: Harness) -> None:
        running = await harness.running(client_host="127.0.0.2")
        client = await harness.peer()

        client.send(_datagram(b"x"), running.address)

        await until(lambda: harness.relay.dropped[DropReason.SOURCE] == 1)
        assert running.vendor_relay.received.empty()

    async def test_a_source_port_other_than_the_one_the_client_named(
        self, harness: Harness
    ) -> None:
        named, other = await harness.peer(), await harness.peer()
        running = await harness.running(client_port=named.address[1])

        other.send(_datagram(b"other"), running.address)
        named.send(_datagram(b"named"), running.address)

        assert (await running.vendor_relay.next())[0] == _datagram(b"named")
        assert harness.relay.dropped == {DropReason.SOURCE: 1}

    async def test_an_answer_that_fails_a_check(self, harness: Harness) -> None:
        running = await harness.running()
        client = await harness.peer()
        client.send(_datagram(b"x"), running.address)
        _, upstream = await running.vendor_relay.next()

        running.vendor_relay.send(b"\x00\x00\x01" + _datagram(b"fragment")[3:], upstream)
        running.vendor_relay.send(b"\x00\x00\x00\x07" + bytes(8), upstream)
        running.vendor_relay.send(_datagram(b"good"), upstream)

        assert (await client.next())[0] == _datagram(b"good")
        assert harness.relay.dropped == {DropReason.HEADER: 2}

    @pytest.mark.parametrize("host", [GOOGLE[0], "2607:f8b0:4004:c1b::64", "www.google.com"])
    async def test_an_answer_from_a_source_port_other_than_443(
        self, harness: Harness, host: str
    ) -> None:
        running = await harness.running()
        client = await harness.peer()
        client.send(_datagram(b"x"), running.address)
        _, upstream = await running.vendor_relay.next()

        running.vendor_relay.send(_datagram(b"late", host, 53), upstream)
        running.vendor_relay.send(_datagram(b"good", host), upstream)

        assert (await client.next())[0] == _datagram(b"good", host)
        assert harness.relay.dropped == {DropReason.REPLY_PORT: 1}

    async def test_an_answer_from_another_ip_than_the_relays(self, harness: Harness) -> None:
        running = await harness.running()
        client = await harness.peer()
        client.send(_datagram(b"x"), running.address)
        await running.vendor_relay.next()
        upstream = running.association._upstreams[client.address[1]]
        await until(lambda: upstream.transport is not None)
        assert upstream.transport is not None
        vendor_side = upstream.transport.get_protocol()

        vendor_side.datagram_received(
            _datagram(b"spoofed"), ("10.9.9.9", running.vendor_relay.address[1])
        )  # type: ignore[attr-defined]

        assert harness.relay.dropped == {DropReason.SOURCE: 1}
        assert client.received.empty()

    async def test_write_pressure_drops_rather_than_queues(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        running = await harness.running()
        client = await harness.peer()
        client.send(_datagram(b"x"), running.address)
        _, address = await running.vendor_relay.next()
        upstream = running.association._upstreams[client.address[1]]
        await until(lambda: upstream.transport is not None)
        # Every transport now holds more than the limit allows.
        monkeypatch.setattr(udp_relay, "WRITE_PRESSURE_BYTES", -1)

        client.send(_datagram(b"to the vendor"), running.address)
        running.vendor_relay.send(_datagram(b"to the client"), address)

        await until(lambda: harness.relay.dropped[DropReason.WRITE_PRESSURE] == 2)
        assert running.vendor_relay.received.empty()
        assert client.received.empty()


class TestUpstreamSockets:
    async def test_a_30_second_gap_keeps_the_socket_and_120_seconds_idle_closes_it(
        self, harness: Harness, clock: Clock
    ) -> None:
        running = await harness.running()
        client = await harness.peer()
        client.send(_datagram(b"x"), running.address)
        _, first = await running.vendor_relay.next()
        upstream = running.association._upstreams[client.address[1]]

        clock.now += 30
        harness.relay.sweep()
        client.send(_datagram(b"x"), running.address)
        _, again = await running.vendor_relay.next()
        clock.now += UPSTREAM_IDLE_SECONDS - 1
        harness.relay.sweep()
        kept = running.association._upstreams.get(client.address[1])
        clock.now += 1
        harness.relay.sweep()

        assert again == first
        assert kept is upstream
        assert running.association._upstreams == {}
        assert upstream.closed
        assert upstream.transport is not None and upstream.transport.is_closing()
        client.send(_datagram(b"x"), running.address)
        await running.vendor_relay.next()
        assert running.association._upstreams[client.address[1]] is not upstream

    async def test_one_socket_past_the_limit_closes_the_least_recently_used(
        self, harness: Harness, clock: Clock
    ) -> None:
        running = await harness.running()
        clients = [await harness.peer() for _ in range(MAX_UPSTREAMS + 1)]
        upstreams: dict[int, tuple[str, int]] = {}
        for index, client in enumerate(clients[:MAX_UPSTREAMS]):
            clock.now += 1
            client.send(_datagram(b"x"), running.address)
            upstreams[index] = (await running.vendor_relay.next())[1]

        clock.now += 1
        clients[0].send(_datagram(b"x"), running.address)
        reused = (await running.vendor_relay.next())[1]
        clock.now += 1
        clients[MAX_UPSTREAMS].send(_datagram(b"x"), running.address)
        await running.vendor_relay.next()

        assert reused == upstreams[0]
        assert set(running.association._upstreams) == {
            client.address[1] for index, client in enumerate(clients) if index != 1
        }

    async def test_sockets_ask_for_the_largest_receive_buffer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rmem_max = Path("/proc/sys/net/core/rmem_max")
        largest = int(rmem_max.read_text()) if rmem_max.exists() else 1 << 20
        (tmp_path / "rmem_max").write_text(f"{largest}\n")
        monkeypatch.setattr(udp_relay, "RMEM_MAX_PATH", tmp_path / "rmem_max")
        harness = Harness(UdpRelay())
        try:
            running = await harness.running()
            client = await harness.peer()
            client.send(_datagram(b"x"), running.address)
            await running.vendor_relay.next()
            client_facing = running.association._client_side.transport
            assert client_facing is not None
            upstream = running.association._upstreams[client.address[1]].sock
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as fresh:
                default = fresh.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)

            for sock in (client_facing.get_extra_info("socket"), upstream):
                assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF) > default
        finally:
            await harness.close()


def _waiting_for_vendor(running: Running, port: int) -> list[bytes]:
    """The datagrams of the client source ``port`` waiting while its vendor association opens."""
    upstream = running.association._upstreams.get(port)
    return (upstream.waiting or []) if upstream is not None else []


class TestVendorAssociationPerPort:
    """Each client source port reaches the vendor through a vendor association of its own, all in the association's one
    vendor session: the first port takes the one the location check went through, every other opens its own while its
    datagrams wait. Each vendor association hears from one gateway socket alone, so however a vendor's relay picks the
    socket an answer goes to, a port gets its own answers only."""

    @REPLY_BEHAVIOURS
    async def test_two_ports_each_get_only_their_own_answers(
        self, harness: Harness, kind: Callable[[], VendorRelay]
    ) -> None:
        running = await harness.running(vendor_kind=kind, shared=False)
        first, second = await harness.peer(), await harness.peer()
        first.send(_datagram(b"a"), running.address)
        _, first_upstream = await running.vendor_relay.next()
        second.send(_datagram(b"b"), running.address)
        await until(lambda: len(running.vendor.ends) == 2)
        second_relay = running.vendor.ends[1].relay
        _, second_upstream = await second_relay.next()
        # The first port sends last, as a relay keeping one socket per association would send every answer to it.
        first.send(_datagram(b"a again"), running.address)
        await running.vendor_relay.next()

        second_relay.send(_datagram(b"for b"), second_upstream)
        running.vendor_relay.send(_datagram(b"for a"), first_upstream)

        assert (await first.next())[0] == _datagram(b"for a")
        assert (await second.next())[0] == _datagram(b"for b")
        await asyncio.sleep(0.05)
        assert first.received.empty() and second.received.empty()
        assert running.vendor_relay.sources == [first_upstream]
        assert second_relay.sources == [second_upstream]
        # The first port took the vendor association the association was set up with; the second opened one.
        upstreams = running.association._upstreams
        assert upstreams[first.address[1]].vendor is running.vendor.ends[0].association
        assert upstreams[second.address[1]].vendor is running.vendor.ends[1].association
        assert running.vendor.opened == 1
        harness.relay.sweep()
        assert running.hooks.flushes == [{None: (9, 10)}]
        assert harness.relay.dropped == {}

    @REPLY_BEHAVIOURS
    async def test_a_lookup_from_another_port_during_live_traffic_loses_no_answer(
        self, harness: Harness, kind: Callable[[], VendorRelay]
    ) -> None:
        running = await harness.running(vendor_kind=kind, shared=False)
        running.vendor.names["b.example"] = PINNED
        first, second = await harness.peer(), await harness.peer()
        first.send(_datagram(b"live"), running.address)
        _, first_upstream = await running.vendor_relay.next()

        for index in range(5):
            running.vendor_relay.send(_datagram(b"answer %d" % index), first_upstream)
        second.send(_datagram(b"named", "b.example"), running.address)
        for index in range(5, 10):
            running.vendor_relay.send(_datagram(b"answer %d" % index), first_upstream)
        await until(lambda: len(running.vendor.ends) == 2)
        second_relay = running.vendor.ends[1].relay
        data, second_upstream = await second_relay.next()

        assert data == _datagram(b"named", PINNED)
        assert [(await first.next())[0] for _ in range(10)] == [
            _datagram(b"answer %d" % index) for index in range(10)
        ]
        assert second_relay.queried_from == [second_upstream]
        assert running.vendor_relay.lookups == []
        assert harness.relay.lookups == {LookupResult.PINNED: 1}
        assert harness.relay.dropped == {}
        assert second.received.empty()

    @REPLY_BEHAVIOURS
    async def test_a_lookup_from_a_port_carrying_live_traffic_loses_none_of_its_answers(
        self, harness: Harness, kind: Callable[[], VendorRelay]
    ) -> None:
        running = await harness.running(vendor_kind=kind)
        relay = running.vendor_relay
        relay.names["b.example"] = PINNED
        client = await harness.peer()
        client.send(_datagram(b"live"), running.address)
        _, upstream = await relay.next()

        for index in range(5):
            relay.send(_datagram(b"answer %d" % index), upstream)
        client.send(_datagram(b"named", "b.example"), running.address)
        for index in range(5, 10):
            relay.send(_datagram(b"answer %d" % index), upstream)

        assert (await relay.next())[0] == _datagram(b"named", PINNED)
        assert [(await client.next())[0] for _ in range(10)] == [
            _datagram(b"answer %d" % index) for index in range(10)
        ]
        assert relay.queried_from == [upstream]
        assert harness.relay.lookups == {LookupResult.PINNED: 1}
        assert harness.relay.dropped == {}
        harness.relay.sweep()
        # The resolver's answer is neither relayed nor metered.
        assert running.hooks.flushes == [{None: (9, 10 * len(b"answer 0"))}]
        assert harness.relay.datagrams == {Direction.SENT: 2, Direction.RECEIVED: 10}

    async def test_a_new_ports_datagrams_wait_while_its_vendor_association_opens_then_go_in_order(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        gate = running.vendor.gate = asyncio.Event()
        first, second = await harness.peer(), await harness.peer()
        first.send(_datagram(b"first"), running.address)
        await running.vendor_relay.next()

        for index in range(3):
            second.send(_datagram(b"%d" % index), running.address)
        await until(lambda: len(_waiting_for_vendor(running, second.address[1])) == 3)
        assert running.vendor_relay.received.empty()
        # Its control connection counts from the start of the open, beside its upstream socket.
        assert harness.relay.sockets == 5
        gate.set()

        assert [(await running.vendor_relay.next())[0] for _ in range(3)] == [
            _datagram(b"%d" % index) for index in range(3)
        ]
        assert running.association._upstreams[second.address[1]].waiting is None
        assert harness.relay.dropped == {} and harness.relay.sockets == 5

    async def test_past_the_most_that_wait_for_a_vendor_association_datagrams_are_dropped(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        side = running.association._client_side
        side.datagram_received(_datagram(b"first"), CLIENT)
        gate = running.vendor.gate = asyncio.Event()

        for index in range(VENDOR_DATAGRAMS + 2):
            side.datagram_received(_datagram(b"%d" % index), OTHER_CLIENT)
        assert harness.relay.dropped == {DropReason.VENDOR: 2}
        gate.set()

        received = [(await running.vendor_relay.next())[0] for _ in range(VENDOR_DATAGRAMS + 1)]
        assert received == [_datagram(b"first")] + [
            _datagram(b"%d" % index) for index in range(VENDOR_DATAGRAMS)
        ]

    @pytest.mark.parametrize("failure", ["refused", "too slow"])
    async def test_a_vendor_association_that_does_not_open_drops_what_waited_and_the_next_datagram_tries_again(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch, failure: str
    ) -> None:
        monkeypatch.setattr(udp_relay, "VENDOR_SECONDS", 0.1)
        running = await harness.running()
        side = running.association._client_side
        side.datagram_received(_datagram(b"first"), CLIENT)
        await running.vendor_relay.next()
        if failure == "refused":
            running.vendor.refusal = SocksRefusedError("Connection not allowed by ruleset", 2)
        else:
            running.vendor.gate = asyncio.Event()

        for payload in (b"a", b"b"):
            side.datagram_received(_datagram(payload), OTHER_CLIENT)
        upstream = running.association._upstreams[OTHER_CLIENT[1]]
        await until(lambda: upstream.task is None)

        assert harness.relay.dropped == {DropReason.VENDOR: 2}
        # The port stays, with its upstream socket and the room for its control connection.
        assert running.association._upstreams[OTHER_CLIENT[1]] is upstream
        assert upstream.waiting is None and harness.relay.sockets == 5
        running.vendor.refusal = running.vendor.gate = None
        side.datagram_received(_datagram(b"again"), OTHER_CLIENT)
        assert (await running.vendor_relay.next())[0] == _datagram(b"again")
        assert running.vendor.opened == 2
        running.client_control.feed_eof()
        await asyncio.wait_for(running.task, 5)
        # Still one QUIC connection for the port that tried again.
        assert running.hooks.connections == [(None, False, 0.0), (None, False, 0.0)]
        assert harness.relay.connections == {NameSource.UNKNOWN: 2}

    async def test_the_sweep_closes_an_idle_ports_own_vendor_association_and_keeps_the_first(
        self, harness: Harness, clock: Clock
    ) -> None:
        running = await harness.running()
        first, second = await harness.peer(), await harness.peer()
        for client in (first, second):
            client.send(_datagram(b"x"), running.address)
            await running.vendor_relay.next()

        clock.now += UPSTREAM_IDLE_SECONDS
        harness.relay.sweep()

        assert running.association._upstreams == {}
        assert await running.vendor.ends[1].closed_by_the_gateway()
        assert not running.vendor.ends[0].association.writer.is_closing()
        assert not running.association.closed and harness.relay.sockets == 2
        # The first vendor association carries no other port: the first port's next datagram opens one of its own.
        first.send(_datagram(b"again"), running.address)
        await running.vendor_relay.next()
        assert running.vendor.opened == 2
        assert running.association._upstreams[first.address[1]].vendor is (
            running.vendor.ends[2].association
        )

    async def test_a_port_past_the_upstream_limit_closes_the_vendor_association_of_the_one_it_replaces(
        self, harness: Harness, clock: Clock
    ) -> None:
        running = await harness.running()
        clients = [await harness.peer() for _ in range(MAX_UPSTREAMS + 1)]
        for client in clients[:MAX_UPSTREAMS]:
            clock.now += 1
            client.send(_datagram(b"x"), running.address)
            await running.vendor_relay.next()
        clock.now += 1
        # The first port used again: the second is the least recently used.
        clients[0].send(_datagram(b"x"), running.address)
        await running.vendor_relay.next()

        clock.now += 1
        clients[MAX_UPSTREAMS].send(_datagram(b"x"), running.address)
        await running.vendor_relay.next()

        assert await running.vendor.ends[1].closed_by_the_gateway()
        assert clients[1].address[1] not in running.association._upstreams
        assert harness.relay.sockets == 3 + 2 * (MAX_UPSTREAMS - 1)

    async def test_an_association_that_ends_closes_every_vendor_control_connection(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        clients = [await harness.peer() for _ in range(3)]
        for client in clients:
            client.send(_datagram(b"x"), running.address)
            await running.vendor_relay.next()
        gate = running.vendor.gate = asyncio.Event()
        opening = await harness.peer()
        opening.send(_datagram(b"waits"), running.address)
        await until(lambda: running.vendor.opened == 3)

        running.client_control.feed_eof()

        assert await asyncio.wait_for(running.task, 5) is AssociationEnd.CLIENT_CLOSED
        for end in running.vendor.ends:
            assert await end.closed_by_the_gateway()
        assert harness.relay.sockets == 0
        # The open under way stopped with it; what waited for it reached nothing, counts no request and is dropped.
        gate.set()
        await asyncio.sleep(0.05)
        assert len(running.vendor.ends) == 3
        assert len(running.hooks.connections) == 3
        assert harness.relay.dropped == {DropReason.VENDOR: 1}

    async def test_the_vendor_closing_a_ports_own_vendor_association_closes_that_port_alone(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        first, second = await harness.peer(), await harness.peer()
        for client in (first, second):
            client.send(_datagram(b"x"), running.address)
            await running.vendor_relay.next()
        upstream = running.association._upstreams[second.address[1]]

        running.vendor.ends[1].writer.close()

        await until(lambda: upstream.closed)
        assert second.address[1] not in running.association._upstreams
        assert not running.association.closed and harness.relay.sockets == 3
        assert running.hooks.connections == [(None, False, 0.0)]
        # Its next datagram opens another; the first port goes on as it was.
        second.send(_datagram(b"again"), running.address)
        assert (await running.vendor_relay.next())[0] == _datagram(b"again")
        first.send(_datagram(b"on"), running.address)
        assert (await running.vendor_relay.next())[0] == _datagram(b"on")
        assert running.vendor.opened == 2

    async def test_after_an_echo_through_the_first_vendor_association_the_first_port_opens_its_own(
        self, harness: Harness
    ) -> None:
        running = await harness.running(shared=False, echoed=True)
        client = await harness.peer()

        client.send(_datagram(b"x"), running.address)

        await until(lambda: len(running.vendor.ends) == 2)
        assert (await running.vendor.ends[1].relay.next())[0] == _datagram(b"x")
        assert running.vendor_relay.sources == []
        assert harness.relay.sockets == 4
        # The first one, which the location check went through, still ends the association once the vendor closes it.
        running.vendor_writer.close()
        assert await asyncio.wait_for(running.task, 5) is AssociationEnd.VENDOR_CLOSED
        assert await running.vendor.ends[1].closed_by_the_gateway()
        assert harness.relay.sockets == 0

    @pytest.mark.parametrize("vendor", ["opening", "refused"])
    async def test_a_blacklisted_site_on_a_new_port_is_refused_at_once_whatever_its_vendor_association_does(
        self, harness: Harness, vendor: str
    ) -> None:
        """The blacklist judges a port's datagrams before any waits for its vendor association, and only a datagram it
        lets through opens one."""
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        running.association._client_side.datagram_received(_datagram(b"first"), CLIENT)
        await running.vendor_relay.next()
        client = await harness.peer()
        connection, (initial, _) = _client("blocked.example")
        header = socks5.udp_header("blocked.example", 443)

        client.send(_datagram(initial, "blocked.example"), running.address)
        data, _ = await client.next()
        assert _refuses(connection, data[len(header) :]) and running.vendor.opened == 0

        if vendor == "opening":
            running.vendor.gate = asyncio.Event()
        else:
            running.vendor.refusal = SocksRefusedError("Connection not allowed by ruleset", 2)
        client.send(_datagram(b"allowed"), running.address)
        await until(lambda: running.vendor.opened == 1)
        client.send(_datagram(initial, "blocked.example"), running.address)
        data, _ = await client.next()

        assert data.startswith(header)
        assert harness.relay.dropped[DropReason.DOMAIN] == 2
        assert running.vendor_relay.received.empty()

    async def test_past_the_upstream_limit_a_new_port_waits_for_a_quiet_one_rather_than_cutting_a_busy_one(
        self, harness: Harness, clock: Clock
    ) -> None:
        running = await harness.running()
        clients = [await harness.peer() for _ in range(MAX_UPSTREAMS + 1)]
        for client in clients[:MAX_UPSTREAMS]:
            client.send(_datagram(b"x"), running.address)
            await running.vendor_relay.next()
        clock.now += UPSTREAM_REPLACE_SECONDS - 1
        newcomer = clients[MAX_UPSTREAMS]

        with structlog.testing.capture_logs() as logs:
            for _ in range(3):
                newcomer.send(_datagram(b"new"), running.address)
            await until(lambda: harness.relay.dropped[DropReason.AT_CAPACITY] == 3)

        # No vendor association opened for it, none cut, and the relay's socket cap is not what dropped it.
        assert running.vendor.opened == MAX_UPSTREAMS - 1 and _warnings(logs) == []
        assert newcomer.address[1] not in running.association._upstreams
        clients[0].send(_datagram(b"on"), running.address)
        assert (await running.vendor_relay.next())[0] == _datagram(b"on")
        # The least recently used one quiet for long enough, the new port takes its place.
        clock.now += 1
        newcomer.send(_datagram(b"new"), running.address)
        assert (await running.vendor_relay.next())[0] == _datagram(b"new")
        assert clients[1].address[1] not in running.association._upstreams
        assert await running.vendor.ends[1].closed_by_the_gateway()
        assert running.vendor.opened == MAX_UPSTREAMS

    async def test_at_the_socket_cap_a_new_port_takes_the_place_only_of_one_that_frees_room_for_it(
        self, clock: Clock
    ) -> None:
        """Sixteen ports fill a cap of 33: two sockets for the association, one for the port on the first vendor
        association and two for each other. A new port needs two, which the first port would not free."""
        harness = Harness(UdpRelay(max_sockets=33, clock=clock))
        try:
            running = await harness.running()
            clients = [await harness.peer() for _ in range(MAX_UPSTREAMS + 1)]
            for client in clients[:MAX_UPSTREAMS]:
                client.send(_datagram(b"x"), running.address)
                await running.vendor_relay.next()
            assert harness.relay.sockets == 33
            clock.now += UPSTREAM_REPLACE_SECONDS
            newcomer = clients[MAX_UPSTREAMS]

            newcomer.send(_datagram(b"new"), running.address)
            await until(lambda: harness.relay.dropped[DropReason.AT_CAPACITY] == 1)
            assert set(running.association._upstreams) == {
                client.address[1] for client in clients[:MAX_UPSTREAMS]
            }

            # The first port busy again, the least recently used has a vendor association of its own to free.
            clients[0].send(_datagram(b"x"), running.address)
            await running.vendor_relay.next()
            newcomer.send(_datagram(b"new"), running.address)
            assert (await running.vendor_relay.next())[0] == _datagram(b"new")
            assert clients[1].address[1] not in running.association._upstreams
            assert harness.relay.sockets == 33
        finally:
            await harness.close()

    async def test_a_lookup_whose_port_closed_first_is_asked_again_from_the_next_port_to_send_the_name(
        self, harness: Harness
    ) -> None:
        running = await harness.running(shared=False)
        running.vendor.names["x.example"] = PINNED
        first, second = await harness.peer(), await harness.peer()
        first.send(_datagram(b"live"), running.address)
        await running.vendor_relay.next()
        second.send(_datagram(b"live"), running.address)
        await until(lambda: len(running.vendor.ends) == 2)
        second_relay = running.vendor.ends[1].relay
        await second_relay.next()
        second_relay.silent = True
        second.send(_datagram(b"asks", "x.example"), running.address)
        first.send(_datagram(b"waits", "x.example"), running.address)
        pins = running.association._pins
        await until(lambda: b"x.example" in pins and len(pins[b"x.example"].waiting or []) == 2)

        # The vendor closes the port that asked: what waited goes by name once.
        running.vendor.ends[1].writer.close()
        assert (await running.vendor_relay.next())[0] == _datagram(b"waits", "x.example")
        assert harness.relay.lookups == {LookupResult.FALLBACK: 1}
        assert b"x.example" not in pins

        first.send(_datagram(b"again", "x.example"), running.address)
        assert (await running.vendor_relay.next())[0] == _datagram(b"again", PINNED)
        assert running.vendor_relay.lookups == ["x.example"]
        assert harness.relay.lookups == {LookupResult.FALLBACK: 1, LookupResult.PINNED: 1}


class TestSocketCount:
    """Every socket the relay holds counts from its bind until it is closed, whichever way it closes; the relay's ends
    are in TestEnding."""

    async def test_an_association_and_its_upstream_sockets_count_until_each_closes(
        self, harness: Harness, clock: Clock
    ) -> None:
        running = await harness.running()
        # Its client-facing socket and its first vendor association's control connection.
        assert harness.relay.sockets == 2
        first, second = await harness.peer(), await harness.peer()
        first.send(_datagram(b"x"), running.address)
        await running.vendor_relay.next()
        clock.now += 60
        second.send(_datagram(b"x"), running.address)
        await running.vendor_relay.next()
        # The first port's upstream socket, on the first vendor association; the second's, with the control connection
        # of a vendor association of its own.
        assert harness.relay.sockets == 5

        # The first upstream socket idle for 2 minutes, the second for one; the first vendor association stays.
        clock.now += UPSTREAM_IDLE_SECONDS - 60
        harness.relay.sweep()
        assert set(running.association._upstreams) == {second.address[1]}
        assert harness.relay.sockets == 4

        running.association.close()
        assert harness.relay.sockets == 0

    async def test_a_socket_past_the_upstream_limit_takes_the_place_of_the_one_it_closes(
        self, harness: Harness, clock: Clock
    ) -> None:
        running = await harness.running()
        for client in [await harness.peer() for _ in range(MAX_UPSTREAMS + 1)]:
            clock.now += 1
            client.send(_datagram(b"x"), running.address)
            await running.vendor_relay.next()

        # The first port, on the first vendor association, was the least recently used: each one left has its own.
        assert len(running.association._upstreams) == MAX_UPSTREAMS
        assert harness.relay.sockets == 2 + 2 * MAX_UPSTREAMS

    async def test_a_socket_that_cannot_be_bound_counts_nothing(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(RelayUnavailableError) as refused:
            # An address this host does not have (TEST-NET-1).
            await harness.relay.associate("192.0.2.1", LOCAL)
        assert refused.value.reason is AssociateRefusal.NO_SOCKET and harness.relay.sockets == 0
        running = await harness.running()

        def refuse(*_args: object) -> None:
            raise OSError(errno.EMFILE, "Too many open files")

        monkeypatch.setattr(socket.socket, "bind", refuse)
        running.association._client_side.datagram_received(_datagram(b"x"), CLIENT)
        monkeypatch.undo()

        assert harness.relay.dropped == {DropReason.SOCKET: 1}
        assert running.association._upstreams == {} and harness.relay.sockets == 2

    async def test_a_socket_no_transport_could_take_is_closed_and_counted_closed(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        running = await harness.running()
        association = running.association

        async def refuse(*_args: object, **_kwargs: object) -> None:
            raise OSError("no transport")

        monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", refuse)
        association._client_side.datagram_received(_datagram(b"x"), CLIENT)
        upstream = association._upstreams[CLIENT[1]]
        assert harness.relay.sockets == 3

        await until(lambda: upstream.closed)
        assert association._upstreams == {} and upstream.sock.fileno() == -1
        assert harness.relay.sockets == 2

    async def test_a_socket_closed_while_a_transport_was_being_made_for_it_is_counted_once(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        running = await harness.running()
        association = running.association
        asked, answer = asyncio.Event(), asyncio.Event()

        async def refuse_later(*_args: object, **_kwargs: object) -> None:
            asked.set()
            await answer.wait()
            raise OSError("no transport")

        monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", refuse_later)
        association._client_side.datagram_received(_datagram(b"x"), CLIENT)
        upstream = association._upstreams[CLIENT[1]]
        await asked.wait()
        association.close()
        # Counted closed at once; the socket itself waits for the transport being made, which owns it meanwhile.
        assert harness.relay.sockets == 0 and upstream.sock.fileno() != -1

        answer.set()
        await until(lambda: upstream.sock.fileno() == -1)
        assert harness.relay.sockets == 0


class TestSocketCap:
    """At ``max_sockets`` a new association is refused and a new QUIC connection dropped; a warning says so at most once
    a minute."""

    async def test_an_associate_is_refused_counted_and_warned_of(self, clock: Clock) -> None:
        """The first association holds two sockets, leaving three, one short of what the next may need."""
        relay = UdpRelay(max_sockets=5, clock=clock)
        try:
            held = await relay.associate(LOCAL, LOCAL)
            with structlog.testing.capture_logs() as logs:
                for _ in range(2):
                    with pytest.raises(RelayUnavailableError) as refused:
                        await relay.associate(LOCAL, LOCAL)
            held.close()
            again = await relay.associate(LOCAL, LOCAL)

            assert refused.value.reason is AssociateRefusal.AT_CAPACITY
            assert relay.refused == {AssociateRefusal.AT_CAPACITY: 2}
            assert [
                (entry["event"], entry["setting"], entry["max_sockets"])
                for entry in _warnings(logs)
            ] == [(AT_CAPACITY_WARNING, "OCTOPROX_UDP_RELAY_MAX_SOCKETS", 5)]
            assert (relay.sockets, relay.associations) == (2, 1) and not again.closed
        finally:
            await relay.stop()

    async def test_an_associate_is_refused_without_room_for_its_first_quic_connection(
        self, clock: Clock
    ) -> None:
        """Three sockets left would take the client-facing socket, the first vendor association's control connection
        and the first upstream socket, but not the vendor association of its own the first port needs after an HTTP/3
        echo, whose first datagram would be dropped: refused instead."""
        harness = Harness(UdpRelay(max_sockets=6, clock=clock))
        try:
            running = await harness.running()
            client = await harness.peer()
            client.send(_datagram(b"x"), running.address)
            await running.vendor_relay.next()
            assert harness.relay.sockets == 3

            with pytest.raises(RelayUnavailableError) as refused:
                await harness.relay.associate(LOCAL, LOCAL)
            assert (
                refused.value.reason is AssociateRefusal.AT_CAPACITY and harness.relay.sockets == 3
            )

            # The upstream socket reaped, four are left: room for one more association.
            clock.now += UPSTREAM_IDLE_SECONDS
            harness.relay.sweep()
            admitted = await harness.relay.associate(LOCAL, LOCAL)
            assert harness.relay.sockets == 4 and not admitted.closed
        finally:
            await harness.close()

    async def test_a_new_quic_connection_is_dropped_and_the_open_ones_go_on(
        self, clock: Clock
    ) -> None:
        """The second port needs two sockets, its upstream one and its own vendor association's control connection,
        with one left."""
        harness = Harness(UdpRelay(max_sockets=4, clock=clock))
        try:
            running = await harness.running()
            first, second = await harness.peer(), await harness.peer()
            first.send(_datagram(b"first"), running.address)
            await running.vendor_relay.next()

            with structlog.testing.capture_logs() as logs:
                second.send(_datagram(b"second"), running.address)
                await until(lambda: harness.relay.dropped[DropReason.AT_CAPACITY] == 1)
            first.send(_datagram(b"again"), running.address)
            assert (await running.vendor_relay.next())[0] == _datagram(b"again")
            assert [entry["event"] for entry in _warnings(logs)] == [AT_CAPACITY_WARNING]

            # The first connection's socket reaped, the second gets one, and a vendor association.
            clock.now += UPSTREAM_IDLE_SECONDS
            harness.relay.sweep()
            second.send(_datagram(b"second"), running.address)
            assert (await running.vendor_relay.next())[0] == _datagram(b"second")
            assert harness.relay.dropped == {DropReason.AT_CAPACITY: 1}
            assert harness.relay.sockets == 4
        finally:
            await harness.close()


class OpenFileLimits:
    """The process's open-file limits as :func:`raise_open_file_limit` reads and sets them, so the test process's own
    stay as they are."""

    def __init__(self, soft: int, hard: int, *, refuse: bool = False) -> None:
        self.limits = (soft, hard)
        self.refuse = refuse
        self.set: list[tuple[int, int]] = []

    @classmethod
    def patched(
        cls, monkeypatch: pytest.MonkeyPatch, soft: int, hard: int, *, refuse: bool = False
    ) -> Self:
        """Limits of ``soft`` and ``hard`` in place of the real ones while the test runs; ``refuse`` fails every set."""
        limits = cls(soft, hard, refuse=refuse)
        monkeypatch.setattr(resource, "getrlimit", limits.getrlimit)
        monkeypatch.setattr(resource, "setrlimit", limits.setrlimit)
        return limits

    def getrlimit(self, which: int) -> tuple[int, int]:
        assert which == resource.RLIMIT_NOFILE
        return self.limits

    def setrlimit(self, which: int, limits: tuple[int, int]) -> None:
        assert which == resource.RLIMIT_NOFILE
        self.set.append(limits)
        if self.refuse:
            raise ValueError("current limit exceeds maximum limit")
        self.limits = limits


class TestOpenFileLimit:
    """The gateway raises its soft open-file limit to the hard one at start, and the relay keeps its cap within half of
    the limit in force."""

    def test_the_soft_limit_is_raised_to_a_finite_hard_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        limits = OpenFileLimits.patched(monkeypatch, 1024, 4096)

        assert raise_open_file_limit() == 4096
        assert limits.set == [(4096, 4096)]

    def test_a_refused_raise_keeps_the_soft_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """As older macOS refuses a soft limit of RLIM_INFINITY."""
        infinity = resource.RLIM_INFINITY
        limits = OpenFileLimits.patched(monkeypatch, 256, infinity, refuse=True)

        assert raise_open_file_limit() == 256
        assert limits.set == [(infinity, infinity)] and limits.limits == (256, infinity)

    def test_a_soft_limit_at_the_hard_one_is_left_as_it_is(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        limits = OpenFileLimits.patched(monkeypatch, resource.RLIM_INFINITY, resource.RLIM_INFINITY)

        assert raise_open_file_limit() == resource.RLIM_INFINITY
        assert limits.set == []

    def test_no_limit_leaves_the_cap_as_configured(self) -> None:
        """RLIM_INFINITY is -1 on Linux, under any cap, so it is told apart by name."""
        relay = UdpRelay()
        with structlog.testing.capture_logs() as logs:
            relay.fit_open_file_limit(resource.RLIM_INFINITY)

        assert relay.max_sockets == MAX_SOCKETS
        assert _warnings(logs) == []

    @pytest.mark.parametrize(
        ("limit", "cap"),
        [(1024, 512), (4096, 2048), (23_999, 11_999), (24_000, 12_000), (1_048_576, 12_000)],
    )
    def test_a_limit_under_twice_the_cap_halves_it(self, limit: int, cap: int) -> None:
        relay = UdpRelay(max_sockets=12_000)
        relay.fit_open_file_limit(limit)

        assert relay.max_sockets == cap

    async def test_a_lowered_cap_is_warned_of_once_and_is_the_cap_in_force(
        self, clock: Clock
    ) -> None:
        relay = UdpRelay(max_sockets=12_000, clock=clock)
        try:
            with structlog.testing.capture_logs() as logs:
                relay.fit_open_file_limit(10)
                held = await relay.associate(LOCAL, LOCAL)
                with pytest.raises(RelayUnavailableError):
                    await relay.associate(LOCAL, LOCAL)

            assert [
                (
                    entry["event"],
                    entry["setting"],
                    entry.get("configured_max_sockets"),
                    entry["max_sockets"],
                )
                for entry in _warnings(logs)
            ] == [
                (LOWERED_WARNING, "OCTOPROX_UDP_RELAY_MAX_SOCKETS", 12_000, 5),
                (AT_CAPACITY_WARNING, "OCTOPROX_UDP_RELAY_MAX_SOCKETS", None, 5),
            ]
            assert _warnings(logs)[0]["open_file_limit"] == 10
            assert not held.closed
        finally:
            await relay.stop()


class TestPorts:
    async def test_ports_of_the_range_go_round_robin_and_rest_once_closed(
        self, clock: Clock
    ) -> None:
        first, last = _free_port_range(3)
        relay = UdpRelay(port_range=(first, last), clock=clock)
        try:
            a = await relay.associate(LOCAL, LOCAL)
            b = await relay.associate(LOCAL, LOCAL)
            # A reply named its port to the client.
            a.advertised = True
            a.close()
            c = await relay.associate(LOCAL, LOCAL)
            with pytest.raises(RelayUnavailableError) as refused:
                await relay.associate(LOCAL, LOCAL)
            clock.now += PORT_REST_SECONDS - 1
            with pytest.raises(RelayUnavailableError):
                await relay.associate(LOCAL, LOCAL)
            clock.now += 1
            d = await relay.associate(LOCAL, LOCAL)

            assert [a.port, b.port, c.port, d.port] == [first, first + 1, first + 2, first]
            assert refused.value.reason is AssociateRefusal.NO_PORT
            assert relay.refused == {AssociateRefusal.NO_PORT: 2}
            assert relay.associations == 3
        finally:
            await relay.stop()

    async def test_a_port_no_reply_named_is_free_again_at_once(self, clock: Clock) -> None:
        """A refused ASSOCIATE was never told its port, so no late datagram can reach the next association on it."""
        first, last = _free_port_range(1)
        relay = UdpRelay(port_range=(first, last), clock=clock)
        try:
            refused = await relay.associate(LOCAL, LOCAL)
            refused.close()
            await until(lambda: _bindable(first))
            answered = await relay.associate(LOCAL, LOCAL)
            answered.advertised = True
            answered.close()
            await until(lambda: _bindable(first))
            with pytest.raises(RelayUnavailableError):
                await relay.associate(LOCAL, LOCAL)

            assert refused.port == answered.port == first
        finally:
            await relay.stop()

    async def test_a_port_something_else_holds_is_passed_over(self, clock: Clock) -> None:
        first, last = _free_port_range(2)
        relay = UdpRelay(port_range=(first, last), clock=clock)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as squatter:
                squatter.bind((LOCAL, first))
                association = await relay.associate(LOCAL, LOCAL)

            assert association.port == last
            assert relay.refused == {}
            # The squatter's failed bind took no socket from the count: the association holds its own and its first
            # vendor association's control connection.
            assert relay.sockets == 2
        finally:
            await relay.stop()

    async def test_without_a_range_the_kernel_picks_the_port(self) -> None:
        relay = UdpRelay()
        try:
            association = await relay.associate("::ffff:127.0.0.1", LOCAL)

            assert association.port != 0
            assert not _bindable(association.port)
        finally:
            await relay.stop()

    def test_replies_name_the_advertised_host_or_else_the_local_address(self) -> None:
        assert UdpRelay().advertised("::ffff:10.0.0.5") == "10.0.0.5"
        assert UdpRelay(advertise_host="203.0.113.7").advertised("10.0.0.5") == "203.0.113.7"


class TestRelayOff:
    async def test_an_associate_without_admit_is_refused_and_binds_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nothing depends on the listener asking admit first: associate refuses too, counted the same way."""
        relay = UdpRelayOff()
        made: list[tuple[object, ...]] = []
        monkeypatch.setattr(socket, "socket", lambda *args: made.append(args))

        with pytest.raises(RelayOffError):
            await relay.associate(LOCAL, LOCAL)

        assert made == []
        assert relay.associations == 0
        assert relay.refused == {AssociateRefusal.RELAY_OFF: 1}


class TestMetering:
    async def test_payload_bytes_are_handed_over_every_64_kib_and_on_each_sweep(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        client = await harness.peer()
        per_flush = -(-FLUSH_BYTES // 1000)

        for _ in range(per_flush):
            client.send(_datagram(b"x" * 1000), running.address)
        for _ in range(per_flush):
            _, upstream = await running.vendor_relay.next()
        flushed = list(running.hooks.flushes)
        for _ in range(3):
            running.vendor_relay.send(_datagram(b"y" * 500), upstream)
            await client.next()
        for _ in range(2):
            client.send(_datagram(b"x" * 1000), running.address)
            await running.vendor_relay.next()
        harness.relay.sweep()

        # Its payloads name no site.
        assert flushed == [{None: (per_flush * 1000, 0)}]
        assert running.hooks.flushes == [{None: (per_flush * 1000, 0)}, {None: (2000, 1500)}]
        assert running.hooks.holds == 1
        assert harness.relay.bytes == {
            Direction.SENT: (per_flush + 2) * 1000,
            Direction.RECEIVED: 1500,
        }
        assert harness.relay.datagrams == {Direction.SENT: per_flush + 2, Direction.RECEIVED: 3}
        # One source port: the vendor association the association was set up with carried it all.
        assert running.vendor.opened == 0

    async def test_a_flush_that_is_not_allowed_ends_the_association(self, harness: Harness) -> None:
        running = await harness.running()
        running.hooks.allowed = False
        client = await harness.peer()

        for _ in range(-(-FLUSH_BYTES // 1000)):
            client.send(_datagram(b"x" * 1000), running.address)

        assert await asyncio.wait_for(running.task, 5) is AssociationEnd.NOT_ALLOWED
        assert running.association.closed
        assert len(running.hooks.flushes) == 1

    async def test_a_connector_that_stops_taking_udp_ends_the_association(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        running.hooks.udp = False

        harness.relay.sweep()

        assert await asyncio.wait_for(running.task, 5) is AssociationEnd.NO_UDP
        assert running.hooks.holds == 0


class TestSiteNames:
    """Each client source port is one QUIC connection, named by its header, else by its ClientHello; its bytes count
    under its name once the name settles."""

    async def test_a_header_naming_the_site_names_the_connection_at_once(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        side = running.association._client_side
        first, second = _client_hello("other.example")
        _by_name(running, "WWW.Google.com.")

        side.datagram_received(_datagram(first, "WWW.Google.com."), CLIENT)
        side.datagram_received(_datagram(second), CLIENT)
        harness.relay.sweep()

        # The header wins: the ClientHello, asking for another site, is never read.
        assert running.association._upstreams[CLIENT[1]].reader is None
        assert running.hooks.flushes == [{"www.google.com": (len(first) + len(second), 0)}]
        assert harness.relay.connections == {NameSource.HEADER: 1}

    async def test_a_connection_whose_header_carries_an_ip_is_named_by_its_client_hello(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        client = await harness.peer()
        first, second = _client_hello()

        client.send(_datagram(first), running.address)
        assert (await running.vendor_relay.next())[0] == _datagram(first)
        harness.relay.sweep()
        client.send(_datagram(second), running.address)
        await running.vendor_relay.next()
        harness.relay.sweep()

        # Nothing was handed over while it was being named, then both datagrams' bytes under its name.
        assert running.hooks.flushes == [{}, {SITE: (len(first) + len(second), 0)}]
        assert harness.relay.connections == {NameSource.HANDSHAKE: 1}

    async def test_an_unreadable_connection_counts_under_none(self, harness: Harness) -> None:
        running = await harness.running()

        running.association._client_side.datagram_received(_datagram(b"not quic"), CLIENT)
        harness.relay.sweep()

        assert running.hooks.flushes == [{None: (8, 0)}]
        assert harness.relay.connections == {NameSource.UNKNOWN: 1}

    async def test_a_connection_whose_first_four_datagrams_carry_no_client_hello_counts_under_none(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        side = running.association._client_side
        datagrams = [_datagram(_zero_rtt(index)) for index in range(NAME_DATAGRAMS)]

        for datagram in datagrams[:-1]:
            side.datagram_received(datagram, CLIENT)
        named_before = running.association._upstreams[CLIENT[1]].settled
        side.datagram_received(datagrams[-1], CLIENT)
        harness.relay.sweep()

        assert not named_before
        assert running.hooks.flushes == [
            {None: (sum(len(_zero_rtt(index)) for index in range(NAME_DATAGRAMS)), 0)}
        ]
        assert harness.relay.connections == {NameSource.UNKNOWN: 1}

    async def test_a_connection_that_ends_before_it_is_named_counts_under_none(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        first, _ = _client_hello()
        running.association._client_side.datagram_received(_datagram(first), CLIENT)

        running.client_control.feed_eof()
        await asyncio.wait_for(running.task, 5)

        assert running.hooks.flushes == [{None: (len(first), 0)}]
        assert running.hooks.connections == [(None, False, 0.0)]
        assert harness.relay.connections == {NameSource.UNKNOWN: 1}


class TestPinningSiteNames:
    """A site name a header carries is looked up once per association at the resolver, through the vendor's relay, and
    its datagrams leave for the address found, so the vendor never looks it up again per datagram."""

    async def test_a_named_datagram_waits_for_the_lookup_then_leaves_for_the_address_found(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        relay = running.vendor_relay
        relay.names["www.google.com"] = PINNED
        client = await harness.peer()

        client.send(_datagram(b"initial", "www.google.com"), running.address)
        data, upstream = await relay.next()
        relay.send(_datagram(b"answer", PINNED), upstream)

        # The answer comes back under the header the vendor's relay put on it.
        assert data == _datagram(b"initial", PINNED)
        assert await client.next() == (_datagram(b"answer", PINNED), running.address)
        assert relay.lookups == ["www.google.com"]
        assert harness.relay.lookups == {LookupResult.PINNED: 1}
        # Asked from the connection's own socket, so through its vendor association, and with no socket of its own.
        assert relay.queried_from == [upstream]
        assert harness.relay.sockets == 3

    async def test_every_connection_to_a_name_shares_its_one_lookup_and_keeps_its_order(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        relay = running.vendor_relay
        relay.names["www.google.com"] = PINNED
        relay.held = []
        first, second = await harness.peer(), await harness.peer()

        for index in range(3):
            first.send(_datagram(b"first %d" % index, "www.google.com"), running.address)
            second.send(_datagram(b"second %d" % index, "www.google.com"), running.address)
        await until(lambda: bool(relay.lookups))
        relay.release()
        received = [(await relay.next())[0] for _ in range(6)]

        for client in (b"first", b"second"):
            assert [data for data in received if client in data] == [
                _datagram(client + b" %d" % index, PINNED) for index in range(3)
            ]
        assert relay.lookups == ["www.google.com"]

    async def test_datagrams_past_the_most_that_wait_for_a_lookup_are_dropped(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        relay = running.vendor_relay
        relay.names["www.google.com"] = PINNED
        relay.held = []
        side = running.association._client_side

        for index in range(LOOKUP_DATAGRAMS + 2):
            side.datagram_received(_datagram(b"%d" % index, "www.google.com"), CLIENT)
        assert harness.relay.dropped == {DropReason.LOOKUP: 2}
        await until(lambda: bool(relay.lookups))
        relay.release()

        received = [(await relay.next())[0] for _ in range(LOOKUP_DATAGRAMS)]
        assert received == [_datagram(b"%d" % index, PINNED) for index in range(LOOKUP_DATAGRAMS)]

    async def test_no_answer_in_time_sends_the_name_on_by_name_for_the_associations_life(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(udp_relay, "LOOKUP_SECONDS", 0.2)
        running = await harness.running()
        relay = running.vendor_relay
        relay.silent = True
        client = await harness.peer()

        client.send(_datagram(b"initial", "www.google.com"), running.address)
        assert (await relay.next())[0] == _datagram(b"initial", "www.google.com")
        client.send(_datagram(b"again", "www.google.com"), running.address)
        assert (await relay.next())[0] == _datagram(b"again", "www.google.com")

        # Asked again halfway, then never again.
        assert relay.lookups == ["www.google.com", "www.google.com"]
        assert harness.relay.lookups == {LookupResult.FALLBACK: 1}
        assert harness.relay.sockets == 3

    @pytest.mark.parametrize(
        "address", [None, "10.1.2.3", "127.0.0.1", "100.64.0.1", "224.0.0.251"]
    )
    async def test_an_answer_without_a_global_unicast_address_sends_the_name_on_by_name(
        self, harness: Harness, address: str | None
    ) -> None:
        running = await harness.running()
        relay = running.vendor_relay
        if address is not None:
            relay.names["www.google.com"] = address
        client = await harness.peer()

        client.send(_datagram(b"initial", "www.google.com"), running.address)

        assert (await relay.next())[0] == _datagram(b"initial", "www.google.com")
        assert harness.relay.lookups == {LookupResult.FALLBACK: 1}

    async def test_the_first_global_unicast_address_of_the_answer_is_pinned(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        relay = running.vendor_relay
        relay.names["www.google.com"] = ["10.0.0.5", PINNED]
        client = await harness.peer()

        client.send(_datagram(b"initial", "www.google.com"), running.address)

        assert (await relay.next())[0] == _datagram(b"initial", PINNED)
        assert harness.relay.lookups == {LookupResult.PINNED: 1}

    async def test_at_the_socket_cap_a_name_is_still_looked_up_from_its_connections_socket(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        relay = running.vendor_relay
        relay.names["www.google.com"] = PINNED
        client = await harness.peer()
        client.send(_datagram(b"first"), running.address)
        await relay.next()
        harness.relay.max_sockets = harness.relay.sockets

        client.send(_datagram(b"named", "www.google.com"), running.address)

        assert (await relay.next())[0] == _datagram(b"named", PINNED)
        assert harness.relay.lookups == {LookupResult.PINNED: 1}
        assert harness.relay.dropped == {} and harness.relay.sockets == 3

    async def test_a_pinned_connection_counts_under_the_name_its_header_carried(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        relay = running.vendor_relay
        relay.names["www.google.com"] = PINNED
        client = await harness.peer()

        client.send(_datagram(b"x", "www.google.com"), running.address)
        _, upstream = await relay.next()
        relay.send(_datagram(b"answer", PINNED), upstream)
        await client.next()
        harness.relay.sweep()

        assert running.hooks.flushes == [{"www.google.com": (1, 6)}]
        assert running.hooks.connections == [("www.google.com", True, 0.0)]
        assert harness.relay.connections == {NameSource.HEADER: 1}

    async def test_a_name_the_blacklist_lists_is_never_looked_up(self, harness: Harness) -> None:
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        relay = running.vendor_relay
        client = await harness.peer()

        client.send(_datagram(b"blocked", "blocked.example"), running.address)
        client.send(_datagram(b"allowed", "www.google.com"), running.address)

        assert (await relay.next())[0] == _datagram(b"allowed", "www.google.com")
        assert relay.lookups == ["www.google.com"]

    async def test_on_a_blacklist_connector_a_port_counts_under_the_site_that_reached_the_exit_first(
        self, harness: Harness
    ) -> None:
        """Two sites the blacklist lets through from one port, each waiting for its lookup: the port counts under the
        one whose datagram reached the exit first, not the last one let through."""
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        relay = running.vendor_relay
        relay.names["a.example"] = PINNED
        held: list[tuple[bytes, tuple[str, int]]] = []
        relay.held = held
        side = running.association._client_side

        side.datagram_received(_datagram(b"a", "a.example"), CLIENT)
        side.datagram_received(_datagram(b"b", "b.example"), CLIENT)
        await until(lambda: len(held) == 2)
        relay.send(*held.pop(relay.lookups.index("a.example")))
        assert (await relay.next())[0] == _datagram(b"a", PINNED)
        relay.release()
        assert (await relay.next())[0] == _datagram(b"b", "b.example")
        running.client_control.feed_eof()
        await asyncio.wait_for(running.task, 5)

        assert running.hooks.flushes == [{"a.example": (2, 0)}]
        assert [(name, answered) for name, answered, _ in running.hooks.connections] == [
            ("a.example", False)
        ]

    async def test_a_name_past_the_most_lookups_under_way_goes_by_name(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        relay = running.vendor_relay
        relay.held = []
        side = running.association._client_side

        for index in range(MAX_LOOKUPS):
            side.datagram_received(_datagram(b"x", f"site{index}.example"), CLIENT)
        side.datagram_received(_datagram(b"late", "late.example"), CLIENT)

        assert (await relay.next())[0] == _datagram(b"late", "late.example")
        assert harness.relay.lookups == {LookupResult.FALLBACK: 1}
        await until(lambda: len(relay.lookups) == MAX_LOOKUPS)
        relay.release()
        for _ in range(MAX_LOOKUPS):
            await relay.next()
        assert harness.relay.lookups == {LookupResult.FALLBACK: MAX_LOOKUPS + 1}

        # The lookups that ended left their places free: a new name is looked up and pinned.
        relay.names["again.example"] = PINNED
        side.datagram_received(_datagram(b"again", "again.example"), CLIENT)
        assert (await relay.next())[0] == _datagram(b"again", PINNED)
        assert harness.relay.lookups == {
            LookupResult.FALLBACK: MAX_LOOKUPS + 1,
            LookupResult.PINNED: 1,
        }

    async def test_past_the_most_names_kept_the_least_recently_used_is_forgotten_and_looked_up_again(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(udp_relay, "MAX_PINS", 2)
        running = await harness.running()
        relay = running.vendor_relay
        client = await harness.peer()

        # b.example used again leaves c.example the least recently used, so the second a.example forgets c.example and
        # the last b.example is still pinned.
        for name in ("a.example", "b.example", "c.example", "b.example", "a.example", "b.example"):
            client.send(_datagram(b"x", name), running.address)
            await relay.next()

        assert relay.lookups == ["a.example", "b.example", "c.example", "a.example"]

    async def test_an_association_that_ends_during_a_lookup_drops_what_waited(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seconds = 0.5
        monkeypatch.setattr(udp_relay, "LOOKUP_SECONDS", seconds)
        running = await harness.running()
        relay = running.vendor_relay
        relay.silent = True
        client = await harness.peer()
        client.send(_datagram(b"initial", "www.google.com"), running.address)
        await until(lambda: bool(relay.lookups))

        running.client_control.feed_eof()
        await asyncio.wait_for(running.task, 5)

        # The lookup ends with it, its query never sent again halfway.
        assert harness.relay.sockets == 0
        await asyncio.sleep(seconds / 2)
        assert relay.lookups == ["www.google.com"]
        assert relay.received.empty()
        assert harness.relay.lookups == {}
        # Nothing of it reached the exit, so it counts no request.
        assert running.hooks.connections == []

    async def test_only_the_answer_to_the_query_asked_from_the_socket_settles_the_lookup(
        self, harness: Harness
    ) -> None:
        """Told by the resolver's address in its header, its query ID and its question; any other datagram from the
        resolver is dropped as one from a port other than 443. None reaches the client or its counts."""
        running = await harness.running()
        relay = running.vendor_relay
        relay.names["www.google.com"] = PINNED
        held: list[tuple[bytes, tuple[str, int]]] = []
        relay.held = held
        client = await harness.peer()
        client.send(_datagram(b"initial", "www.google.com"), running.address)
        await until(lambda: bool(held))
        answer, upstream = held[0]
        query_id = int.from_bytes(answer[len(RESOLVER_HEADER) : len(RESOLVER_HEADER) + 2], "big")

        for wrong in (
            RESOLVER_HEADER
            + dns_answer(dns_query.a_query("www.google.com", query_id ^ 1), PINNED),
            RESOLVER_HEADER + dns_answer(dns_query.a_query("other.example", query_id), PINNED),
            RESOLVER_HEADER + b"\x00",
            socks5.udp_header("8.8.8.8", 53) + answer[len(RESOLVER_HEADER) :],
        ):
            relay.send(wrong, upstream)
        await until(lambda: harness.relay.dropped[DropReason.REPLY_PORT] == 4)
        assert harness.relay.lookups == {}
        relay.send(answer, upstream)

        assert (await relay.next())[0] == _datagram(b"initial", PINNED)
        assert harness.relay.lookups == {LookupResult.PINNED: 1}
        assert harness.relay.dropped == {DropReason.REPLY_PORT: 4}
        harness.relay.sweep()
        assert client.received.empty()
        assert running.hooks.flushes == [{"www.google.com": (7, 0)}]
        assert harness.relay.datagrams[Direction.RECEIVED] == 0
        assert running.hooks.connections == []


class TestRelayAnsweringItsLatestSource:
    """A vendor's relay that sends every answer to the gateway socket it last heard from hands a lookup's late answers
    to the QUIC connection's socket it was asked from: they never reach the client, and count as neither an answer nor
    bytes received."""

    async def test_an_answer_to_the_query_sent_again_after_the_name_was_pinned_is_dropped(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(udp_relay, "LOOKUP_SECONDS", 0.4)
        running = await harness.running(vendor_kind=LatestSourceRelay)
        relay = running.vendor_relay
        relay.names["www.google.com"] = PINNED
        held: list[tuple[bytes, tuple[str, int]]] = []
        relay.held = held
        client = await harness.peer()

        client.send(_datagram(b"initial", "www.google.com"), running.address)
        # The query and, halfway through the lookup, the same query again: the first answer comes after both.
        await until(lambda: len(held) == 2)
        relay.send(*held.pop(0))
        data, upstream = await relay.next()
        relay.send(*held.pop(0))
        relay.send(_datagram(b"answer", PINNED), upstream)

        assert data == _datagram(b"initial", PINNED)
        assert await client.next() == (_datagram(b"answer", PINNED), running.address)
        assert harness.relay.dropped == {DropReason.REPLY_PORT: 1}
        assert harness.relay.lookups == {LookupResult.PINNED: 1}
        harness.relay.sweep()
        assert running.hooks.flushes == [{"www.google.com": (7, 6)}]
        assert running.hooks.connections == [("www.google.com", True, 0.0)]

    async def test_answers_after_the_lookup_fell_back_leave_a_silent_connection_unanswered(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(udp_relay, "LOOKUP_SECONDS", 0.2)
        running = await harness.running(vendor_kind=LatestSourceRelay)
        relay = running.vendor_relay
        relay.names["www.google.com"] = PINNED
        relay.held = []
        client = await harness.peer()

        client.send(_datagram(b"initial", "www.google.com"), running.address)
        assert (await relay.next())[0] == _datagram(b"initial", "www.google.com")
        relay.release()
        await until(lambda: harness.relay.dropped[DropReason.REPLY_PORT] == 2)
        running.client_control.feed_eof()
        await asyncio.wait_for(running.task, 5)

        assert client.received.empty()
        assert harness.relay.lookups == {LookupResult.FALLBACK: 1}
        assert running.hooks.connections == [("www.google.com", False, 0.0)]
        assert running.hooks.flushes == [{"www.google.com": (7, 0)}]


class TestConnectionCounts:
    """Each QUIC connection is one request on its host row: answered at its first answer, or unanswered once closed."""

    async def test_counted_once_at_its_first_answer_or_unanswered_when_it_closes(
        self, harness: Harness, clock: Clock
    ) -> None:
        running = await harness.running()
        answered, unanswered = await harness.peer(), await harness.peer()
        answered.send(_datagram(b"x", "www.google.com"), running.address)
        _, upstream = await running.vendor_relay.next()
        unanswered.send(_datagram(b"y"), running.address)
        await running.vendor_relay.next()

        clock.now += 0.25
        for _ in range(2):
            running.vendor_relay.send(_datagram(b"answer", "www.google.com"), upstream)
            await answered.next()
        counted = list(running.hooks.connections)
        clock.now += 0.25
        running.client_control.feed_eof()
        await asyncio.wait_for(running.task, 5)

        assert counted == [("www.google.com", True, 250.0)]
        assert running.hooks.connections == [("www.google.com", True, 250.0), (None, False, 500.0)]
        assert running.hooks.flushes == [{"www.google.com": (1, 12), None: (1, 0)}]

    async def test_an_answer_before_the_name_settles_is_counted_once_it_does(
        self, harness: Harness, clock: Clock
    ) -> None:
        running = await harness.running()
        client = await harness.peer()
        first, second = _client_hello()
        client.send(_datagram(first), running.address)
        _, upstream = await running.vendor_relay.next()

        clock.now += 0.5
        running.vendor_relay.send(_datagram(b"ack"), upstream)
        await client.next()
        assert running.hooks.connections == []
        clock.now += 0.5
        client.send(_datagram(second), running.address)
        await running.vendor_relay.next()

        assert running.hooks.connections == [(SITE, True, 500.0)]

    async def test_an_idle_connection_closed_by_the_sweep_is_counted_then(
        self, harness: Harness, clock: Clock
    ) -> None:
        running = await harness.running()
        _by_name(running, "www.google.com")
        running.association._client_side.datagram_received(
            _datagram(b"x", "www.google.com"), CLIENT
        )

        clock.now += UPSTREAM_IDLE_SECONDS
        harness.relay.sweep()

        assert running.hooks.connections == [
            ("www.google.com", False, UPSTREAM_IDLE_SECONDS * 1000)
        ]
        assert running.hooks.flushes == [{"www.google.com": (1, 0)}]


class TestDomainBlacklist:
    """On a connector with a domain blacklist, a connection's datagrams wait for its name, then go on or are dropped."""

    async def test_a_connection_waits_for_its_name_and_goes_on_when_its_site_is_allowed(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        side = running.association._client_side
        first, second = _client_hello()

        side.datagram_received(_datagram(first), CLIENT)
        waiting = _waiting(running)
        side.datagram_received(_datagram(second), CLIENT)

        assert waiting == [_datagram(first)]
        assert [(await running.vendor_relay.next())[0] for _ in range(2)] == [
            _datagram(first),
            _datagram(second),
        ]
        assert harness.relay.dropped == {}
        assert harness.relay.connections == {NameSource.HANDSHAKE: 1}

    async def test_a_connection_to_a_blacklisted_site_is_dropped_whole(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {SITE}
        side = running.association._client_side
        first, second = _client_hello()

        side.datagram_received(_datagram(first), CLIENT)
        side.datagram_received(_datagram(second), CLIENT)
        # Later ones: a retransmitted Initial, and early data, to the ID it opened with.
        side.datagram_received(_datagram(first), CLIENT)
        side.datagram_received(_datagram(_zero_rtt(cid=_cid(first))), CLIENT)
        # Another connection, to a site the blacklist does not list, goes through meanwhile.
        side.datagram_received(_datagram(b"other", "www.google.com"), (LOCAL, CLIENT[1] + 1))

        assert (await running.vendor_relay.next())[0] == _datagram(b"other", "www.google.com")
        assert harness.relay.dropped == {DropReason.DOMAIN: 4}
        harness.relay.sweep()
        # Dropped datagrams' bytes are not counted.
        assert running.hooks.flushes == [{"www.google.com": (5, 0)}]
        assert running.vendor_relay.received.empty()

    async def test_a_header_name_is_checked_at_once(self, harness: Harness) -> None:
        running = await harness.running()
        running.hooks.blacklist = {"www.google.com"}
        side = running.association._client_side

        side.datagram_received(_datagram(b"x", "www.google.com"), CLIENT)
        side.datagram_received(_datagram(b"y", "www.google.com.au"), (LOCAL, CLIENT[1] + 1))

        assert (await running.vendor_relay.next())[0] == _datagram(b"y", "www.google.com.au")
        assert harness.relay.dropped == {DropReason.DOMAIN: 1}
        assert _waiting(running) == []

    @pytest.mark.parametrize("first", ["allowed.example", "blocked.example"])
    async def test_each_datagram_naming_a_site_is_checked_by_its_own_name(
        self, harness: Harness, first: str
    ) -> None:
        """A client sending to several sites from one socket gets each datagram judged by the site the vendor sends it
        to, not by the name its source port was first seen with."""
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        side = running.association._client_side
        sites = [
            first,
            "allowed.example" if first == "blocked.example" else "blocked.example",
            first,
        ]

        for index, site in enumerate(sites):
            side.datagram_received(_datagram(bytes([index]), site), CLIENT)
        allowed = [
            _datagram(bytes([index]), site)
            for index, site in enumerate(sites)
            if site == "allowed.example"
        ]

        assert [(await running.vendor_relay.next())[0] for _ in allowed] == allowed
        assert harness.relay.dropped == {DropReason.DOMAIN: len(sites) - len(allowed)}
        running.client_control.feed_eof()
        await asyncio.wait_for(running.task, 5)
        assert running.vendor_relay.received.empty()
        # Its bytes and its one request on the site that reached the exit, never on the blocked one.
        assert running.hooks.flushes == [{"allowed.example": (len(allowed), 0)}]
        assert [(name, answered) for name, answered, _ in running.hooks.connections] == [
            ("allowed.example", False)
        ]

    async def test_a_connection_its_blacklisted_site_kept_from_the_exit_counts_as_no_request(
        self, harness: Harness, clock: Clock
    ) -> None:
        """Nothing of it reached the vendor, as a TCP request to a blacklisted host never reaches the connector: no
        failed request on the site's host row, none for exit reputation."""
        running = await harness.running()
        running.hooks.blacklist = {SITE}
        side = running.association._client_side
        for datagram in _client_hello():
            side.datagram_received(_datagram(datagram), CLIENT)
        side.datagram_received(_datagram(b"x", "www.google.com"), (LOCAL, CLIENT[1] + 1))
        await running.vendor_relay.next()

        clock.now += UPSTREAM_IDLE_SECONDS
        harness.relay.sweep()

        assert harness.relay.dropped == {DropReason.DOMAIN: 2}
        assert running.hooks.connections == [
            ("www.google.com", False, UPSTREAM_IDLE_SECONDS * 1000)
        ]
        assert harness.relay.connections == {NameSource.HANDSHAKE: 1, NameSource.HEADER: 1}

    async def test_the_wait_ends_after_50_ms_and_the_name_is_unknown_from_then_on(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {SITE}
        side = running.association._client_side
        first, second = _client_hello()
        loop = asyncio.get_running_loop()

        side.datagram_received(_datagram(first), CLIENT)
        started = loop.time()
        released = (await running.vendor_relay.next())[0]
        waited = loop.time() - started
        # Its second datagram would have named a blocked site: too late.
        side.datagram_received(_datagram(second), CLIENT)

        assert released == _datagram(first)
        assert waited >= NAME_WAIT_SECONDS * 0.9
        assert (await running.vendor_relay.next())[0] == _datagram(second)
        assert harness.relay.dropped == {}
        assert harness.relay.connections == {NameSource.UNKNOWN: 1}

    async def test_at_most_four_datagrams_wait(self, harness: Harness) -> None:
        running = await harness.running()
        running.hooks.blacklist = {SITE}
        side = running.association._client_side
        # The second half of a ClientHello, again and again: its start never comes.
        _, second = _client_hello()
        datagrams = [_datagram(second)] * NAME_DATAGRAMS

        for datagram in datagrams[:-1]:
            side.datagram_received(datagram, CLIENT)
        waiting = len(_waiting(running))
        side.datagram_received(datagrams[-1], CLIENT)

        assert waiting == NAME_DATAGRAMS - 1
        assert [(await running.vendor_relay.next())[0] for _ in datagrams] == datagrams
        assert harness.relay.connections == {NameSource.UNKNOWN: 1}

    async def test_without_a_blacklist_nothing_waits(self, harness: Harness) -> None:
        running = await harness.running()
        first, _ = _client_hello()

        running.association._client_side.datagram_received(_datagram(first), CLIENT)

        upstream = running.association._upstreams[CLIENT[1]]
        assert not upstream.settled and upstream.connections == {}
        assert (await running.vendor_relay.next())[0] == _datagram(first)

    async def test_a_blacklist_edited_during_the_association_applies_from_the_next_datagram(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        side = running.association._client_side
        side.datagram_received(_datagram(b"1", "www.google.com"), CLIENT)
        assert (await running.vendor_relay.next())[0] == _datagram(b"1", "www.google.com")

        running.hooks.blacklist = {"www.google.com"}
        side.datagram_received(_datagram(b"2", "www.google.com"), CLIENT)
        running.hooks.blacklist = None
        side.datagram_received(_datagram(b"3", "www.google.com"), CLIENT)

        assert (await running.vendor_relay.next())[0] == _datagram(b"3", "www.google.com")
        assert harness.relay.dropped == {DropReason.DOMAIN: 1}


class TestRefusingBlacklistedConnections:
    """A connection the domain blacklist drops has its first Initial packets answered with a QUIC refusal, under the
    header its client sent them with, so the client gives up at once and uses TCP."""

    async def test_a_connection_its_header_names_a_blacklisted_site_is_refused_at_once(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        client = await harness.peer()
        connection, (first, _) = _client("blocked.example")

        client.send(_datagram(first, "blocked.example"), running.address)
        data, source = await client.next()

        header = socks5.udp_header("blocked.example", 443)
        assert source == running.address and data.startswith(header)
        assert _refuses(connection, data[len(header) :])
        assert harness.relay.dropped == {DropReason.DOMAIN: 1}
        assert running.vendor_relay.received.empty()

    @pytest.mark.parametrize("host", [GOOGLE[0], "2607:f8b0:4004:c1b::64"])
    async def test_a_connection_its_client_hello_names_a_blacklisted_site_is_refused(
        self, harness: Harness, host: str
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {SITE}
        client = await harness.peer()
        connection, datagrams = _client(SITE)

        for datagram in datagrams:
            client.send(_datagram(datagram, host), running.address)
        answers = [await client.next() for _ in datagrams]

        # Each Initial packet is answered under the IP address its header carried.
        header = socks5.udp_header(host, 443)
        assert all(
            source == running.address and data.startswith(header) for data, source in answers
        )
        assert _refuses(connection, answers[0][0][len(header) :])
        assert harness.relay.dropped == {DropReason.DOMAIN: len(datagrams)}
        assert harness.relay.connections == {NameSource.HANDSHAKE: 1}
        assert running.vendor_relay.received.empty()

    async def test_only_the_first_three_initial_packets_are_answered(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        client = await harness.peer()
        _, (first, _) = _client("blocked.example")
        side = running.association._client_side

        # The client's Initial, then its retransmissions.
        for _ in range(REFUSALS + 2):
            side.datagram_received(_datagram(first, "blocked.example"), client.address)
        for _ in range(REFUSALS):
            await client.next()
        await asyncio.sleep(0.05)

        assert client.received.empty()
        assert harness.relay.dropped == {DropReason.DOMAIN: REFUSALS + 2}

    async def test_an_answer_write_pressure_kept_back_leaves_its_place_to_a_later_initial(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        client = await harness.peer()
        connection, (first, _) = _client("blocked.example")
        side = running.association._client_side
        limit = udp_relay.WRITE_PRESSURE_BYTES

        # The client-facing socket holds more than the limit allows while the first Initials arrive.
        monkeypatch.setattr(udp_relay, "WRITE_PRESSURE_BYTES", -1)
        for _ in range(REFUSALS):
            side.datagram_received(_datagram(first, "blocked.example"), client.address)
        monkeypatch.setattr(udp_relay, "WRITE_PRESSURE_BYTES", limit)
        side.datagram_received(_datagram(first, "blocked.example"), client.address)
        data, _ = await client.next()
        await asyncio.sleep(0.05)

        assert _refuses(connection, data[len(socks5.udp_header("blocked.example", 443)) :])
        assert client.received.empty()

    @pytest.mark.parametrize(
        "payload",
        [_zero_rtt(), b"not quic", _client_hello()[0][:100]],
        ids=["0-rtt", "not quic", "cut short"],
    )
    async def test_a_datagram_carrying_no_client_initial_is_dropped_unanswered(
        self, harness: Harness, payload: bytes
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        client = await harness.peer()
        connection, (first, _) = _client("blocked.example")
        side = running.association._client_side

        side.datagram_received(_datagram(payload, "blocked.example"), client.address)
        side.datagram_received(_datagram(first, "blocked.example"), client.address)
        data, _ = await client.next()
        await asyncio.sleep(0.05)

        # Only the Initial is answered.
        assert _refuses(connection, data[len(socks5.udp_header("blocked.example", 443)) :])
        assert client.received.empty()
        assert harness.relay.dropped == {DropReason.DOMAIN: 2}

    @pytest.mark.parametrize(
        ("blacklist", "server_name", "host"),
        [
            ({"blocked.example"}, SITE, GOOGLE[0]),
            ({"blocked.example"}, "blocked.example", "www.google.com"),
            ({SITE}, None, GOOGLE[0]),
            (None, "blocked.example", "blocked.example"),
        ],
        ids=["allowed handshake name", "allowed header name", "unknown name", "no blacklist"],
    )
    async def test_a_connection_let_through_is_never_answered(
        self, harness: Harness, blacklist: set[str] | None, server_name: str | None, host: str
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = blacklist
        client = await harness.peer()
        _, datagrams = _client(server_name)

        for datagram in datagrams:
            client.send(_datagram(datagram, host), running.address)
        relayed = [(await running.vendor_relay.next())[0] for _ in datagrams]
        await asyncio.sleep(0.05)

        assert relayed == [_datagram(datagram, host) for datagram in datagrams]
        assert client.received.empty()
        assert harness.relay.dropped == {}

    @pytest.mark.parametrize(
        "authority", [("blocked.example", 443), GOOGLE], ids=["header name", "handshake name"]
    )
    async def test_an_http3_client_is_refused_at_once_rather_than_at_its_timeout(
        self, harness: Harness, authority: tuple[str, int]
    ) -> None:
        """aioquic's HTTP/3 client through the relay fails its handshake with the refusal once its draining period
        (0.6 s) ends, where it would otherwise wait out its own deadline."""
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        # The client reads only where its datagrams go: the association's client-facing address.
        relay = cast(VendorAssociation, SimpleNamespace(relay=running.address))
        loop = asyncio.get_running_loop()
        started = loop.time()

        with pytest.raises(httpx.ConnectError, match=re.escape(REASON.decode())):
            await RelayEchoClient().get(relay, "https://blocked.example/", authority, 10)

        assert loop.time() - started < 2
        assert running.vendor_relay.received.empty()


class QuicSites(asyncio.DatagramProtocol):
    """A vendor's relay with real aioquic servers behind it: each client datagram reaches the server connection its
    Destination Connection ID names, a new one for each new Initial, and each answer comes back under a header naming
    the address the client sent to."""

    def __init__(self, configuration: QuicConfiguration) -> None:
        self._configuration = configuration
        self._servers: dict[bytes, QuicConnection] = {}
        # The Destination Connection ID each server connection was opened with, in order.
        self.opened: list[bytes] = []
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.DatagramTransport, transport)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # type: ignore[override]
        header = socks5.parse_udp_header(data)
        assert header is not None and self.transport is not None
        payload = data[header.length :]
        cid = pull_quic_header(Buffer(data=payload), host_cid_length=8).destination_cid
        server = self._servers.get(cid)
        if server is None:
            server = QuicConnection(
                configuration=self._configuration, original_destination_connection_id=cid
            )
            self._servers[cid] = self._servers[server.host_cid] = server
            self.opened.append(cid)
        now = asyncio.get_running_loop().time()
        server.receive_datagram(payload, CLIENT_ADDRESS, now)
        for answer, _ in server.datagrams_to_send(now):
            self.transport.sendto(socks5.udp_header(header.host, header.port) + answer, addr)


class TestConnectionsSharingASocket:
    """A domain blacklist judges each QUIC connection by its own site, also when a client runs several over one socket,
    told apart by the Destination Connection ID their handshake packets carry and the address they go to."""

    async def test_a_blocked_connection_after_an_allowed_one_is_dropped_and_refused(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        client = await harness.peer()
        side = running.association._client_side
        _, allowed = _client("allowed.example")
        blocked, refused = _client("blocked.example")
        header = len(socks5.udp_header(*GOOGLE))

        for datagram in allowed + refused:
            side.datagram_received(_datagram(datagram), client.address)
        relayed = [(await running.vendor_relay.next())[0] for _ in allowed]
        answers = [(await client.next())[0][header:] for _ in refused]
        await asyncio.sleep(0.05)

        assert relayed == [_datagram(datagram) for datagram in allowed]
        assert _refuses(blocked, answers[0])
        assert running.vendor_relay.received.empty() and client.received.empty()
        assert harness.relay.dropped == {DropReason.DOMAIN: len(refused)}

    async def test_an_allowed_connection_after_a_blocked_one_passes_and_is_never_refused(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        client = await harness.peer()
        side = running.association._client_side
        blocked, refused = _client("blocked.example")
        _, allowed = _client("allowed.example")
        header = len(socks5.udp_header(*GOOGLE))

        for datagram in refused + allowed:
            side.datagram_received(_datagram(datagram), client.address)
        relayed = [(await running.vendor_relay.next())[0] for _ in allowed]
        answers = [(await client.next())[0][header:] for _ in refused]
        await asyncio.sleep(0.05)
        running.client_control.feed_eof()
        await asyncio.wait_for(running.task, 5)

        assert relayed == [_datagram(datagram) for datagram in allowed]
        # Every answer is the blocked connection's refusal, sent to its client's ID.
        assert {_cid(answer) for answer in answers} == {blocked.host_cid}
        assert _refuses(blocked, answers[0])
        assert running.vendor_relay.received.empty() and client.received.empty()
        assert harness.relay.dropped == {DropReason.DOMAIN: len(refused)}
        # The port's bytes and its one request are the allowed site's, which reached the exit, not the blocked one's.
        assert running.hooks.flushes == [{"allowed.example": (sum(map(len, allowed)), 0)}]
        assert [(name, answered) for name, answered, _ in running.hooks.connections] == [
            ("allowed.example", False)
        ]

    async def test_each_blocked_connection_gets_its_own_three_refusals(
        self, harness: Harness
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example", "other.example"}
        client = await harness.peer()
        side = running.association._client_side
        first, first_opening = _client("blocked.example")
        second, second_opening = _client("other.example")
        header = len(socks5.udp_header(*GOOGLE))

        # Each sends its ClientHello, then sends it again as a retransmission.
        for opening in (first_opening, second_opening):
            for datagram in opening * 2:
                side.datagram_received(_datagram(datagram), client.address)
        answers = [(await client.next())[0][header:] for _ in range(2 * REFUSALS)]
        await asyncio.sleep(0.05)

        assert Counter(_cid(answer) for answer in answers) == {
            first.host_cid: REFUSALS,
            second.host_cid: REFUSALS,
        }
        assert client.received.empty()
        assert harness.relay.dropped == {DropReason.DOMAIN: 4 * 2}

    async def test_a_split_client_hello_is_read_and_waits_as_one_connection(
        self, harness: Harness
    ) -> None:
        """Both halves of a post-quantum ClientHello go to one ID: they feed one reader and share one wait, while the
        halves of another connection's come between them."""
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        side = running.association._client_side
        _, blocked = _client("blocked.example")
        _, allowed = _client("allowed.example")

        side.datagram_received(_datagram(blocked[0]), CLIENT)
        side.datagram_received(_datagram(allowed[0]), CLIENT)
        waiting = _waiting(running)
        side.datagram_received(_datagram(blocked[1]), CLIENT)
        side.datagram_received(_datagram(allowed[1]), CLIENT)

        assert waiting == [_datagram(blocked[0]), _datagram(allowed[0])]
        assert [(await running.vendor_relay.next())[0] for _ in allowed] == [
            _datagram(data) for data in allowed
        ]
        assert harness.relay.dropped == {DropReason.DOMAIN: len(blocked)}
        assert _waiting(running) == []
        # The port is still one connection in the counts, named when its first judged connection's name settled.
        assert harness.relay.connections == {NameSource.HANDSHAKE: 1}

    async def test_datagrams_after_the_server_answered_go_on_at_once(
        self, harness: Harness, server_configuration: QuicConfiguration
    ) -> None:
        """After its server's first Initial a client sends Initial packets to the server's ID under keys from the ID it
        first sent to (RFC 9001 section 5.2), the later one with a Handshake packet: its connection passed, so they never
        wait and judge no new connection, nor do datagrams that start with a Handshake or a 1-RTT packet."""
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        association = running.association
        side = association._client_side
        handshake = _handshake(server_configuration, "allowed.example")
        last = handshake.answered[-1]
        handshake_first = last[pull_quic_header(Buffer(data=last)).packet_length :]
        one_rtt = handshake_first[pull_quic_header(Buffer(data=handshake_first)).packet_length :]
        later = [*handshake.answered, handshake_first, one_rtt]
        for datagram in handshake.opening:
            side.datagram_received(_datagram(datagram), CLIENT)
        sent = association._sent_datagrams

        waiting: list[bytes] = []
        for datagram in later:
            side.datagram_received(_datagram(datagram), CLIENT)
            waiting += _waiting(running)

        # Each went to the vendor inside its own callback.
        assert association._sent_datagrams == sent + len(later)
        assert waiting == []
        assert [
            connection.name for connection in association._upstreams[CLIENT[1]].connections.values()
        ] == ["allowed.example"]
        relayed = [(await running.vendor_relay.next())[0] for _ in [*handshake.opening, *later]]
        assert relayed == [_datagram(datagram) for datagram in [*handshake.opening, *later]]
        assert harness.relay.dropped == {}

    async def test_a_new_client_hello_to_the_id_a_server_answered_from_is_still_read(
        self, harness: Harness, server_configuration: QuicConfiguration
    ) -> None:
        """Packets to the server's ID earn it no pass: an Initial packet under keys from its own ID is a ClientHello,
        read and judged whichever IDs came before."""
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        client = await harness.peer()
        side = running.association._client_side
        handshake = _handshake(server_configuration, "allowed.example")
        for datagram in [*handshake.opening, *handshake.answered]:
            side.datagram_received(_datagram(datagram), client.address)
        blocked, refused = _client("blocked.example", cid=_cid(handshake.answered[0]))

        for datagram in refused:
            side.datagram_received(_datagram(datagram), client.address)
        answer = (await client.next())[0]

        assert _refuses(blocked, answer[len(socks5.udp_header(*GOOGLE)) :])
        assert harness.relay.dropped == {DropReason.DOMAIN: len(refused)}

    async def test_a_client_hello_to_a_known_id_at_another_address_is_read(
        self, harness: Harness
    ) -> None:
        """A connection is its ID and the address it goes to: the ID of one let through earns nothing elsewhere."""
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        client = await harness.peer()
        side = running.association._client_side
        _, allowed = _client("allowed.example")
        for datagram in allowed:
            side.datagram_received(_datagram(datagram), client.address)
        blocked, refused = _client("blocked.example", cid=_cid(allowed[0]))

        for datagram in refused:
            side.datagram_received(_datagram(datagram, "142.250.70.99"), client.address)
        answer = (await client.next())[0]

        assert _refuses(blocked, answer[len(socks5.udp_header("142.250.70.99", 443)) :])
        assert harness.relay.dropped == {DropReason.DOMAIN: len(refused)}

    @pytest.mark.parametrize(
        "after_another", [False, True], ids=["first on its socket", "after an allowed one"]
    )
    async def test_a_client_hello_behind_early_data_in_one_datagram_is_read(
        self, harness: Harness, after_another: bool
    ) -> None:
        """A 0-RTT packet to a new ID passes alone, but an Initial packet coalesced after it is read: it can open the
        connection, as one sent alone does."""
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        client = await harness.peer()
        side = running.association._client_side
        _, allowed = _client("allowed.example")
        blocked, (first, second) = _client("blocked.example")
        if after_another:
            for datagram in allowed:
                side.datagram_received(_datagram(datagram), client.address)

        side.datagram_received(_datagram(_zero_rtt(cid=_cid(first)) + first), client.address)
        side.datagram_received(_datagram(second), client.address)
        answer = (await client.next())[0]
        await asyncio.sleep(NAME_WAIT_SECONDS * 2)

        relayed = [
            running.vendor_relay.received.get_nowait()[0]
            for _ in range(running.vendor_relay.received.qsize())
        ]
        assert relayed == ([_datagram(datagram) for datagram in allowed] if after_another else [])
        assert _refuses(blocked, answer[len(socks5.udp_header(*GOOGLE)) :])
        assert harness.relay.dropped == {DropReason.DOMAIN: 2}

    async def test_after_a_retry_the_client_hello_sent_again_is_judged_as_a_new_connection(
        self, harness: Harness, server_configuration: QuicConfiguration
    ) -> None:
        """A Retry gives the client a new ID to send its ClientHello to again, under keys from that ID: it is read as a
        connection of its own and let through, and what the client sends after the server's answer goes on at once."""
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        client = await harness.peer()
        association = running.association
        side = association._client_side
        handshake = _handshake(server_configuration, "allowed.example", retry=True)
        datagrams = [*handshake.opening, *handshake.retried, *handshake.answered]
        for datagram in handshake.opening + handshake.retried:
            side.datagram_received(_datagram(datagram), client.address)
        sent = association._sent_datagrams

        waiting: list[bytes] = []
        for datagram in handshake.answered:
            side.datagram_received(_datagram(datagram), client.address)
            waiting += _waiting(running, client.address[1])
        relayed = [(await running.vendor_relay.next())[0] for _ in datagrams]
        await asyncio.sleep(0.05)

        assert _cid(handshake.retried[0]) != _cid(handshake.opening[0])
        assert association._sent_datagrams == sent + len(handshake.answered)
        assert waiting == []
        assert relayed == [_datagram(datagram) for datagram in datagrams]
        connections = association._upstreams[client.address[1]].connections.values()
        assert [connection.name for connection in connections] == [
            "allowed.example",
            "allowed.example",
        ]
        assert harness.relay.dropped == {}
        assert client.received.empty()

    async def test_past_eight_connections_the_least_recently_used_is_forgotten_and_read_again(
        self, harness: Harness, clock: Clock
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        client = await harness.peer()
        side = running.association._client_side
        clients = [_client("blocked.example") for _ in range(MAX_CONNECTIONS + 1)]
        header = len(socks5.udp_header(*GOOGLE))
        for _, opening in clients:
            clock.now += 1
            for datagram in opening:
                side.datagram_received(_datagram(datagram), client.address)
        upstream = running.association._upstreams[client.address[1]]
        kept = len(upstream.connections)
        oldest, opening = clients[0]

        # Its ClientHello and a retransmission of it: four Initial packets.
        for datagram in opening * 2:
            side.datagram_received(_datagram(datagram), client.address)
        answers = [(await client.next())[0][header:] for _ in range(2 * len(clients) + REFUSALS)]
        await asyncio.sleep(0.05)

        assert kept == MAX_CONNECTIONS
        # Two answers before it was forgotten, then a decision and refusals of its own once read again.
        assert sum(_cid(answer) == oldest.host_cid for answer in answers) == 2 + REFUSALS
        assert client.received.empty()
        assert len(upstream.connections) == MAX_CONNECTIONS

    async def test_a_decision_with_no_packet_for_30_seconds_is_forgotten(
        self, harness: Harness, clock: Clock
    ) -> None:
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        side = running.association._client_side
        for datagram in _client_hello("blocked.example"):
            side.datagram_received(_datagram(datagram), CLIENT)
        upstream = running.association._upstreams[CLIENT[1]]

        clock.now += CONNECTION_IDLE_SECONDS - 1
        harness.relay.sweep()
        kept = len(upstream.connections)
        clock.now += 1
        harness.relay.sweep()

        assert kept == 1
        assert upstream.connections == {}
        assert running.association._upstreams[CLIENT[1]] is upstream

    async def test_connections_whose_headers_name_their_sites_count_their_own_refusals(
        self, harness: Harness
    ) -> None:
        """Each datagram is judged by the name its header carries, and its refusals count against its connection."""
        running = await harness.running()
        running.hooks.blacklist = {"blocked.example"}
        client = await harness.peer()
        side = running.association._client_side
        _, allowed = _client("allowed.example")
        first, first_opening = _client("blocked.example")
        second, second_opening = _client("blocked.example")
        header = len(socks5.udp_header("blocked.example", 443))

        for datagram in allowed:
            side.datagram_received(_datagram(datagram, "allowed.example"), client.address)
        for opening in (first_opening, second_opening):
            for datagram in opening * 2:
                side.datagram_received(_datagram(datagram, "blocked.example"), client.address)
        relayed = [(await running.vendor_relay.next())[0] for _ in allowed]
        answers = [(await client.next())[0][header:] for _ in range(2 * REFUSALS)]
        await asyncio.sleep(0.05)

        assert relayed == [_datagram(datagram, "allowed.example") for datagram in allowed]
        assert Counter(_cid(answer) for answer in answers) == {
            first.host_cid: REFUSALS,
            second.host_cid: REFUSALS,
        }
        assert client.received.empty()
        assert harness.relay.dropped == {DropReason.DOMAIN: 4 * 2}

    async def test_two_real_clients_on_one_socket_one_refused_at_once_and_one_through(
        self, harness: Harness, server_configuration: QuicConfiguration
    ) -> None:
        """Two aioquic connections share one UDP socket and one server address: the one to a blocked site is refused
        within a round trip, and the one to an allowed site completes its handshake with its server."""
        loop = asyncio.get_running_loop()
        transport, sites = await loop.create_datagram_endpoint(
            lambda: QuicSites(server_configuration), local_addr=(LOCAL, 0)
        )
        try:
            running = await harness.running(relay_address=transport.get_extra_info("sockname")[:2])
            running.hooks.blacklist = {"blocked.example"}
            client = await harness.peer()
            blocked, blocked_opening = _client("blocked.example")
            allowed, allowed_opening = _client("allowed.example")
            header = len(socks5.udp_header(*GOOGLE))
            started = loop.time()

            # Each ClientHello takes two datagrams; they go out interleaved.
            for datagram in (
                blocked_opening[0],
                allowed_opening[0],
                blocked_opening[1],
                allowed_opening[1],
            ):
                client.send(_datagram(datagram), running.address)
            refused_after: float | None = None
            completed = False
            while refused_after is None or not completed:
                payload = (await client.next())[0][header:]
                destination = pull_quic_header(
                    Buffer(data=payload), host_cid_length=8
                ).destination_cid
                now = loop.time() - started
                if destination == blocked.host_cid:
                    if refused_after is None:
                        assert _refuses(blocked, payload)
                        refused_after = now
                    continue
                allowed.receive_datagram(payload, SERVER, now)
                for datagram, _ in allowed.datagrams_to_send(now):
                    client.send(_datagram(datagram), running.address)
                while (event := allowed.next_event()) is not None:
                    completed = completed or isinstance(event, HandshakeCompleted)
            running.client_control.feed_eof()
            await asyncio.wait_for(running.task, 5)
        finally:
            transport.close()

        assert refused_after < 1
        # The servers only ever saw the allowed connection.
        assert sites.opened == [_cid(allowed_opening[0])]
        assert harness.relay.dropped == {DropReason.DOMAIN: len(blocked_opening)}
        # The port's one request is the allowed site's, answered, though the blocked connection came first.
        assert [(name, answered) for name, answered, _ in running.hooks.connections] == [
            ("allowed.example", True)
        ]
        assert {name for counts in running.hooks.flushes for name in counts} == {"allowed.example"}


class TestEnding:
    @pytest.mark.parametrize(
        "ending", ["client closes", "vendor closes", "cancelled", "relay stops"]
    )
    async def test_every_end_closes_every_socket_and_completes_once(
        self, harness: Harness, ending: str
    ) -> None:
        running = await harness.running()
        association = running.association
        client = await harness.peer()
        client.send(_datagram(b"payload"), running.address)
        await running.vendor_relay.next()
        upstream = association._upstreams[client.address[1]]
        await until(lambda: upstream.transport is not None)

        if ending == "client closes":
            running.client_control.feed_eof()
        elif ending == "vendor closes":
            running.vendor_writer.close()
        elif ending == "cancelled":
            running.task.cancel()
        else:
            await harness.relay.stop()
        try:
            end = await asyncio.wait_for(running.task, 5)
        except asyncio.CancelledError:
            end = None
        association.close()

        assert (
            end
            == {
                "client closes": AssociationEnd.CLIENT_CLOSED,
                "vendor closes": AssociationEnd.VENDOR_CLOSED,
                "cancelled": None,
                "relay stops": AssociationEnd.STOPPED,
            }[ending]
        )
        assert running.hooks.flushes == [{None: (7, 0)}]
        assert harness.relay.associations == 0
        assert harness.relay.sockets == 0
        assert (
            association._client_side.transport is not None
            and association._client_side.transport.is_closing()
        )
        assert upstream.transport is not None and upstream.transport.is_closing()
        if ending != "vendor closes":
            assert await asyncio.wait_for(running.vendor_reader.read(), 5) == b""
        await until(lambda: _bindable(association.port))


def test_a_round_trip_on_uvloop() -> None:
    """The event loop gateways run on: a raw socket handed to its UDP transport keeps working."""
    uvloop = pytest.importorskip("uvloop")

    async def main() -> None:
        harness = Harness(UdpRelay())
        try:
            running = await harness.running()
            # The second source port opens a vendor association of its own.
            for client in (await harness.peer(), await harness.peer()):
                for payload in (b"first", b"second"):
                    client.send(_datagram(payload), running.address)
                    data, upstream = await running.vendor_relay.next()
                    assert data == _datagram(payload)
                    running.vendor_relay.send(_datagram(payload.upper()), upstream)
                    assert (await client.next())[0] == _datagram(payload.upper())
            assert running.vendor.opened == 1
            running.client_control.feed_eof()
            assert await asyncio.wait_for(running.task, 5) is AssociationEnd.CLIENT_CLOSED
            assert running.hooks.flushes == [{None: (22, 22)}]
            assert await running.vendor.ends[1].closed_by_the_gateway()
        finally:
            await harness.close()

    uvloop.run(main())

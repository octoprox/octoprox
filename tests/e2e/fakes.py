# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The world outside Octoprox, served by the test: a vendor's forwarding HTTP proxy, its SOCKS5 port, and the site behind them.

Each is an asyncio server on a free loopback port of the test's event loop. The HTTP ones speak just enough HTTP/1.1 for
one exchange per connection; the SOCKS5 one speaks RFC 1928 and 1929 through Octoprox's own codec, and relays UDP for as
long as an association's control connection stays open. An echo endpoint that speaks HTTP/3 too runs Octoprox's own
HTTP/3 echo beside an HTTPS twin, and a front end in front of the gateway sends PROXY protocol as nginx does. Stopping
one cancels the connections it still serves before it waits for them.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import socket
import ssl
import struct
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlsplit

from api.core import socks5
from api.core.socks5 import Command, Method, Rep, Socks5Request
from api.core.udp_relay import RESOLVER
from api.geo.echo import build_echo
from api.geo.echo_h3 import ECHO_PATH as QUIC_ECHO_PATH
from api.geo.echo_h3 import EchoH3Outcome, EchoH3Server

if TYPE_CHECKING:
    from api.core.config import Settings

# Where every server listens, and the host of every URL the cluster is given.
LOOPBACK = "127.0.0.1"
# The path the target answers with the caller's exit: the cluster's echo
# endpoint (``geo_lookup_url``), which health checks request through each proxy.
ECHO_PATH = "/ip"
# The exit the target reports at ``ECHO_PATH``, from TEST-NET-3 (RFC 5737):
# no IP database places it, so attribution leaves the proxy's place open.
TARGET_EXIT_IP = "203.0.113.10"
# The target answers ``BYTES_PATH`` followed by a number with that many bytes:
# a download of a known size, as a traffic limit counts it.
BYTES_PATH = "/bytes/"
# Bytes copied per read when tunnelling: one socket buffer.
_CHUNK_BYTES = 65536
# The host the HTTP/3-speaking echo is named by, which its certificate covers: a name, so the vendor resolves it for the
# echo's HTTP/3 through its relay as for its TCP CONNECT.
QUIC_ECHO_HOST = "localhost"
# Request headers addressed to the proxy itself, never passed on to the site.
_HOP_BY_HOP = frozenset({"connection", "keep-alive", "proxy-authorization", "proxy-connection"})


@dataclass(frozen=True)
class Account:
    """A vendor account: what its proxies accept as credentials."""

    username: str
    password: str

    def accepts(self, username: str, password: str) -> bool:
        """Whether these are the account's credentials: its own username, or a session username a vendor builds on it
        (``<username>-...``), with its password."""
        return password == self.password and (username == self.username or username.startswith(f"{self.username}-"))


def basic_credentials(authorization: Sequence[str]) -> tuple[str, str] | None:
    """The username and password of the one Basic ``Proxy-Authorization`` value; None without exactly one readable value."""
    if len(authorization) != 1:
        return None
    scheme, _, token = authorization[0].partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        username, colon, password = base64.b64decode(token, validate=True).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return None
    return (username, password) if colon else None


@dataclass(frozen=True)
class Head:
    """The request line and the headers of an HTTP/1.1 request, as received."""

    method: str
    # The request target: a path, an absolute URL, or ``host:port`` of a CONNECT.
    target: str
    headers: list[tuple[str, str]]

    @classmethod
    async def read(cls, reader: asyncio.StreamReader) -> Head | None:
        """The request line and headers of the next request; None when the peer closed before sending one."""
        line = await reader.readline()
        if not line.strip():
            return None
        headers: list[tuple[str, str]] = []
        while (raw := await reader.readline()) not in (b"\r\n", b"\n", b""):
            name, _, value = raw.decode("latin-1").partition(":")
            headers.append((name.strip(), value.strip()))
        method, target, _version = line.decode("latin-1").strip().split(" ", 2)
        return cls(method, target, headers)

    def values(self, name: str) -> list[str]:
        """Every value of the header ``name`` (lower case), in the order they came."""
        return [value for key, value in self.headers if key.lower() == name]

    @property
    def content_length(self) -> int:
        """The body's length in bytes; 0 when the message declares none."""
        lengths = self.values("content-length")
        return int(lengths[0]) if lengths else 0


@dataclass(frozen=True)
class Carried:
    """One request the vendor endpoint was asked to carry, as it arrived."""

    method: str
    # The absolute URL of a forwarded request, or ``host:port`` of a CONNECT.
    target: str
    # Every Proxy-Authorization value the request bore, in order.
    authorization: list[str]

    @property
    def username(self) -> str | None:
        """The username the request was carried as: its one Basic ``Proxy-Authorization`` value's; None without one."""
        credentials = basic_credentials(self.authorization)
        return credentials[0] if credentials is not None else None


def response(
    status: int, reason: str, body: bytes = b"", *, headers: Sequence[tuple[str, str]] = ()
) -> bytes:
    """A complete response that frames its body by length and closes the connection after it."""
    lines = [
        f"HTTP/1.1 {status} {reason}",
        *(f"{name}: {value}" for name, value in headers),
        f"Content-Length: {len(body)}",
        "Connection: close",
        "",
        "",
    ]
    return "\r\n".join(lines).encode("latin-1") + body


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Copy one direction of a tunnel until its end, then pass the half-close on."""
    try:
        while data := await reader.read(_CHUNK_BYTES):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (ConnectionError, OSError):
        # One leg went away: closing the other tells its peer.
        writer.close()


async def _close(writer: asyncio.StreamWriter) -> None:
    """Close a connection, ignoring a peer that already went."""
    writer.close()
    with contextlib.suppress(ConnectionError, OSError):
        await writer.wait_closed()


class _Server(ABC):
    """An asyncio server on a free port of the loopback address, one task per connection."""

    def __init__(self) -> None:
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int:
        """The port the server listens on."""
        assert self._server is not None, "the server has not started"
        port: int = self._server.sockets[0].getsockname()[1]
        return port

    @property
    def authority(self) -> str:
        """``host:port`` of the server, as a CONNECT names it."""
        return f"{LOOPBACK}:{self.port}"

    async def start(self) -> None:
        """Listen on a free port."""
        self._server = await asyncio.start_server(self._accept, LOOPBACK, 0)

    async def stop(self) -> None:
        """Stop listening, cancel the connections still served, and wait for them."""
        if self._server is None:
            return
        self._server.close()
        for connection in self._connections:
            connection.cancel()
        await asyncio.gather(*self._connections, return_exceptions=True)
        await self._server.wait_closed()

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve one accepted connection, among the connections :meth:`stop` cancels, and close it after."""
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        try:
            await self._serve(reader, writer)
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            # The peer went away mid-exchange: there is no one to answer.
            pass
        finally:
            self._connections.discard(task)
            await _close(writer)

    @abstractmethod
    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve the connection's exchange; it is closed once this returns."""


class _HttpServer(_Server):
    """A server that answers one HTTP/1.1 request per connection."""

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await Head.read(reader)
        if head is not None:
            await self._handle(head, reader, writer)

    @abstractmethod
    async def _handle(self, head: Head, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer the connection's one request, whose body is still to read, or tunnel it."""


class FakeTarget(_HttpServer):
    """The site clients reach through Octoprox: JSON naming each request, the caller's exit at ``ECHO_PATH``, bytes at ``BYTES_PATH``."""

    def __init__(self) -> None:
        super().__init__()
        # The path of every request served, in arrival order.
        self.paths: list[str] = []

    def url(self, path: str) -> str:
        """The absolute URL of ``path`` on this site."""
        return f"http://{self.authority}{path}"

    async def _handle(self, head: Head, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if head.content_length:
            await reader.readexactly(head.content_length)
        path = head.target
        self.paths.append(path)
        if path.startswith(BYTES_PATH):
            body = bytes(int(path.removeprefix(BYTES_PATH)))
            writer.write(response(200, "OK", body, headers=[("Content-Type", "application/octet-stream")]))
        else:
            answer = {"origin": TARGET_EXIT_IP} if path == ECHO_PATH else {"method": head.method, "path": path}
            writer.write(
                response(200, "OK", json.dumps(answer).encode(), headers=[("Content-Type", "application/json")])
            )
        await writer.drain()


class FakeUpstream(_HttpServer):
    """A vendor's HTTP proxy endpoint: checks its credentials, then forwards or tunnels; it can be made to fail or to hang.

    Args:
        username, password: The vendor account whose credentials it accepts in ``Proxy-Authorization``: the account's
            own, or a session username built on it (:meth:`Account.accepts`).
    """

    def __init__(self, username: str, password: str) -> None:
        super().__init__()
        self.username = username
        self.password = password
        self.account = Account(username, password)
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        # The Proxy-Authorization value a request carries with the account's own username.
        self.authorization = f"Basic {token}"
        # While set, every request is answered 503, as a dead vendor endpoint answers.
        self.failing = False
        # Every request it was asked to carry, refused ones included, in arrival order.
        self.carried: list[Carried] = []
        # Requests waiting unanswered now (see hold_next).
        self.held = 0
        # How many of the next requests to hold, and what releases them.
        self._to_hold = 0
        self._released = asyncio.Event()

    def hold_next(self, count: int) -> None:
        """Leave the next ``count`` requests unanswered until :meth:`release`, as a vendor that hangs does."""
        if self._released.is_set():
            self._released = asyncio.Event()
        self._to_hold += count

    def release(self) -> None:
        """Answer every request held, and hold no more."""
        self._to_hold = 0
        self._released.set()

    async def _handle(self, head: Head, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        authorization = head.values("proxy-authorization")
        self.carried.append(Carried(head.method, head.target, authorization))
        if self._to_hold:
            self._to_hold -= 1
            self.held += 1
            try:
                await self._released.wait()
            finally:
                self.held -= 1
        credentials = basic_credentials(authorization)
        if self.failing:
            writer.write(response(503, "Service Unavailable"))
        elif credentials is None or not self.account.accepts(*credentials):
            writer.write(
                response(
                    407, "Proxy Authentication Required", headers=[("Proxy-Authenticate", "Basic")]
                )
            )
        elif head.method == "CONNECT":
            await self._tunnel(reader, writer, head.target)
            return
        else:
            await self._forward(reader, writer, head)
        await writer.drain()

    async def _forward(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, head: Head) -> None:
        """Send an absolute-form request on to its site in origin form and relay the whole answer."""
        url = urlsplit(head.target)
        assert url.hostname is not None, f"not an absolute-form target: {head.target}"
        body = await reader.readexactly(head.content_length) if head.content_length else b""
        path = url.path or "/"
        if url.query:
            path = f"{path}?{url.query}"
        kept = [(name, value) for name, value in head.headers if name.lower() not in _HOP_BY_HOP]
        lines = [
            f"{head.method} {path} HTTP/1.1",
            *(f"{name}: {value}" for name, value in kept),
            "Connection: close",
            "",
            "",
        ]
        site_reader, site_writer = await asyncio.open_connection(url.hostname, url.port or 80)
        try:
            site_writer.write("\r\n".join(lines).encode("latin-1") + body)
            await site_writer.drain()
            writer.write(await site_reader.read())
        finally:
            await _close(site_writer)

    async def _tunnel(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, target: str
    ) -> None:
        """Connect to ``host:port``, say so, and copy both directions until both have ended."""
        host, _, port = target.rpartition(":")
        site_reader, site_writer = await asyncio.open_connection(host, int(port))
        try:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(_pump(reader, site_writer), _pump(site_reader, writer))
        finally:
            await _close(site_writer)


@dataclass(frozen=True)
class SocksCarried:
    """One request the vendor's SOCKS5 port was asked to carry once the credentials passed, as it arrived."""

    username: str
    # The command as sent (``socks5.Command``).
    command: int
    # ``host:port`` of a CONNECT; of a UDP ASSOCIATE, the client address it named (``0.0.0.0:0`` for any).
    target: str


@dataclass(frozen=True)
class CarriedDatagram:
    """One datagram a vendor association carried towards its destination."""

    # The username the association was asked for with.
    username: str
    # ``host:port`` as the datagram's header named it.
    destination: str
    payload: bytes


@dataclass
class SocksAssociation:
    """One UDP ASSOCIATE the vendor's SOCKS5 port granted: the username it was asked for with, and its end."""

    username: str
    # Set once its control connection ended, the relay with it.
    ended: asyncio.Event = field(default_factory=asyncio.Event)


class FakeSocksUpstream(_Server):
    """A vendor's SOCKS5 port (RFC 1928, RFC 1929 auth): CONNECT tunnels, and UDP ASSOCIATE relays datagrams for as long
    as its control connection stays open; it can be made to refuse the credentials or every request.

    An association's relay socket is the one its reply's BND names, and its datagrams leave unwrapped from an exit socket
    of its own, towards the address :attr:`routes` gives their destination. An answer goes back wrapped in the header
    its destination was named with, to whoever sent there last. A DNS query for the resolver Octoprox looks site names
    up at is answered by the relay itself, from :attr:`names`.

    Args:
        username, password: The vendor account whose credentials it accepts (:meth:`Account.accepts`).
    """

    def __init__(self, username: str, password: str) -> None:
        super().__init__()
        self.account = Account(username, password)
        # Where datagrams to a destination (``host:port`` as a header names it) go, as DNS and the internet would
        # decide; datagrams to any other destination are logged and carried nowhere.
        self.routes: dict[str, tuple[str, int]] = {}
        # The IPv4 address the resolver gives a name, as near the exit; no such name for any other.
        self.names: dict[str, str] = {}
        # Every name the resolver was asked for, in arrival order.
        self.lookups: list[str] = []
        # While set, RFC 1929 refuses every username and password.
        self.refuse_credentials = False
        # While set, every request whose credentials passed is refused with this reply code.
        self.refusal: Rep | None = None
        # Every request whose credentials passed, refused ones included, in arrival order.
        self.requests: list[SocksCarried] = []
        # Every association granted, in order.
        self.associations: list[SocksAssociation] = []
        # Every datagram an association carried, in arrival order.
        self.datagrams: list[CarriedDatagram] = []

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            if not await socks5.read_greeting(reader):
                writer.write(socks5.method_reply(Method.NO_ACCEPTABLE))
                return
            writer.write(socks5.method_reply(Method.USERNAME_PASSWORD))
            username, password = await socks5.read_credentials(reader)
            accepted = not self.refuse_credentials and self.account.accepts(username, password)
            writer.write(socks5.auth_reply(accepted))
            await writer.drain()
            if not accepted:
                return
            request = await Socks5Request.read(reader)
        except socks5.Socks5Error:
            # Not SOCKS5, or the peer went away mid-message: closed on.
            return
        self.requests.append(SocksCarried(username, request.cmd, request.target))
        if self.refusal is not None:
            writer.write(socks5.reply(self.refusal))
        elif request.cmd == Command.CONNECT:
            await self._connect(reader, writer, request)
            return
        elif request.cmd == Command.UDP_ASSOCIATE:
            await self._associate(reader, writer, username)
            return
        else:
            writer.write(socks5.reply(Rep.COMMAND_NOT_SUPPORTED))
        await writer.drain()

    async def _connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, request: Socks5Request
    ) -> None:
        """Connect to the destination, say so with the address bound for it, and copy both directions until both ended."""
        try:
            site_reader, site_writer = await asyncio.open_connection(request.host, request.port)
        except OSError:
            writer.write(socks5.reply(Rep.HOST_UNREACHABLE))
            await writer.drain()
            return
        try:
            writer.write(socks5.reply(Rep.SUCCEEDED, *site_writer.get_extra_info("sockname")[:2]))
            await writer.drain()
            await asyncio.gather(_pump(reader, site_writer), _pump(site_reader, writer))
        finally:
            await _close(site_writer)

    async def _associate(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, username: str) -> None:
        """Bind the association's relay and exit, name the relay in the reply, and relay until the control connection ends."""
        loop = asyncio.get_running_loop()
        association = SocksAssociation(username)
        relay = _VendorRelay(self, username)
        transports: list[asyncio.BaseTransport] = []
        try:
            relay_transport, _ = await loop.create_datagram_endpoint(lambda: relay, local_addr=(LOOPBACK, 0))
            transports.append(relay_transport)
            exit_transport, _ = await loop.create_datagram_endpoint(lambda: relay.exit, local_addr=(LOOPBACK, 0))
            transports.append(exit_transport)
            self.associations.append(association)
            writer.write(socks5.reply(Rep.SUCCEEDED, *relay_transport.get_extra_info("sockname")[:2]))
            await writer.drain()
            # RFC 1928: the association ends with its control connection.
            await reader.read()
        finally:
            for transport in transports:
                transport.close()
            association.ended.set()


class _VendorRelay(asyncio.DatagramProtocol):
    """One association's relay socket: Octoprox's datagrams, logged and sent on unwrapped from the exit socket, and the
    answers the exit gets, wrapped back."""

    def __init__(self, vendor: FakeSocksUpstream, username: str) -> None:
        self._vendor = vendor
        self._username = username
        self._transport: asyncio.DatagramTransport | None = None
        self.exit = _VendorExit(self)
        # A destination's address -> the header it was named with, and who sent there last.
        self._flows: dict[tuple[str, int], tuple[bytes, tuple[str, int]]] = {}

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        header = socks5.parse_udp_header(data)
        if header is None or header.frag or data[0] or data[1]:
            return
        destination = socks5.host_port(header.host, header.port)
        payload = data[header.length :]
        if (header.host, header.port) == RESOLVER:
            self._resolve(data[: header.length], payload, addr)
            return
        self._vendor.datagrams.append(CarriedDatagram(self._username, destination, payload))
        address = self._vendor.routes.get(destination)
        if address is None:
            return
        self._flows[address] = (data[: header.length], (addr[0], addr[1]))
        self.exit.send(payload, address)

    def _resolve(self, header: bytes, query: bytes, addr: tuple[str, int]) -> None:
        """Answer a DNS query for a name's A records from the vendor's :attr:`~FakeSocksUpstream.names`."""
        labels, offset = [], 12
        while query[offset]:
            labels.append(query[offset + 1 : offset + 1 + query[offset]].decode())
            offset += 1 + query[offset]
        name = ".".join(labels)
        self._vendor.lookups.append(name)
        question = query[12 : offset + 5]
        address = self._vendor.names.get(name)
        if address is None:
            response = query[:2] + b"\x81\x83" + struct.pack("!HHHH", 1, 0, 0, 0) + question
        else:
            record = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + socket.inet_aton(address)
            response = query[:2] + b"\x81\x80" + struct.pack("!HHHH", 1, 1, 0, 0) + question + record
        if self._transport is not None:
            self._transport.sendto(header + response, addr)

    def answer(self, data: bytes, addr: tuple[str, int]) -> None:
        """Wrap an answer from ``addr`` in the header its destination was named with, for whoever sent there last."""
        flow = self._flows.get((addr[0], addr[1]))
        if flow is not None and self._transport is not None:
            header, sender = flow
            self._transport.sendto(header + data, sender)


class _VendorExit(asyncio.DatagramProtocol):
    """One association's exit socket: where its datagrams leave from, and the answers to them arrive."""

    def __init__(self, relay: _VendorRelay) -> None:
        self._relay = relay
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def send(self, payload: bytes, address: tuple[str, int]) -> None:
        if self._transport is not None:
            self._transport.sendto(payload, address)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._relay.answer(data, addr)


class FakeUdpTarget(asyncio.DatagramProtocol):
    """A site's UDP port: answers each datagram with the address it came from, the vendor's exit, and the datagram
    itself (:meth:`read`)."""

    def __init__(self) -> None:
        self._transport: asyncio.DatagramTransport | None = None
        # Every datagram received, with the address it came from, in arrival order.
        self.received: list[tuple[bytes, tuple[str, int]]] = []

    @property
    def address(self) -> tuple[str, int]:
        """Where it listens."""
        assert self._transport is not None, "the target has not started"
        host, port = self._transport.get_extra_info("sockname")[:2]
        return host, port

    async def start(self) -> None:
        """Listen on a free loopback port."""
        await asyncio.get_running_loop().create_datagram_endpoint(lambda: self, local_addr=(LOOPBACK, 0))

    async def stop(self) -> None:
        """Stop listening."""
        if self._transport is not None:
            self._transport.close()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        source = (addr[0], addr[1])
        self.received.append((data, source))
        if self._transport is not None:
            self._transport.sendto(f"{socks5.host_port(*source)} ".encode() + data, source)

    @staticmethod
    def read(answer: bytes) -> tuple[str, bytes]:
        """The exit (``host:port``) and the datagram an answer names."""
        source, _, payload = answer.partition(b" ")
        return source.decode(), payload


class FakeQuicEcho(_HttpServer):
    """An echo endpoint that speaks HTTP/3, as Octoprox's own ``/echo`` does once configured to: an HTTPS twin on TCP
    answers ``QUIC_ECHO_PATH`` with the caller's address and an ``Alt-Svc`` advertising Octoprox's HTTP/3 echo
    (:class:`~api.geo.echo_h3.EchoH3Server`) on a UDP port of the loopback address, which answers the same over HTTP/3.

    Args:
        settings: The HTTP/3 echo's: its UDP port, and the certificate and key both sides present.
    """

    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.h3 = EchoH3Server(settings, None)
        self._context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        self._context.load_cert_chain(settings.geo_echo_http3_cert_path, settings.geo_echo_http3_key_path)
        # The address of every TCP echo answered, in arrival order.
        self.tcp_echoes: list[str] = []

    @property
    def url(self) -> str:
        """The echo URL, by name as a deployment's: HTTPS on the TCP twin."""
        return f"https://{QUIC_ECHO_HOST}:{self.port}{QUIC_ECHO_PATH}"

    @property
    def authority(self) -> tuple[str, int]:
        """Where it speaks HTTP/3: the URL's host, at the UDP port its ``Alt-Svc`` names."""
        return QUIC_ECHO_HOST, self.h3.port

    @property
    def h3_echoes(self) -> int:
        """The HTTP/3 echoes answered."""
        return self.h3.outcomes[EchoH3Outcome.SERVED]

    async def start(self) -> None:
        """Listen for HTTP/3 on the settings' UDP port, then for HTTPS on a free TCP port."""
        await self.h3.start()
        self._server = await asyncio.start_server(self._accept, LOOPBACK, 0, ssl=self._context)

    async def stop(self) -> None:
        """Stop both sides; the HTTP/3 one may have been stopped already."""
        await super().stop()
        await self.h3.stop()

    async def _handle(self, head: Head, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        url = urlsplit(head.target)
        if url.path != QUIC_ECHO_PATH:
            writer.write(response(404, "Not Found"))
        else:
            address = writer.get_extra_info("peername")[0]
            self.tcp_echoes.append(address)
            echo = build_echo(address, None, dict(parse_qsl(url.query)).get("nonce"))
            writer.write(
                response(
                    200, "OK", echo.model_dump_json(exclude_none=True).encode(),
                    headers=[("Content-Type", "application/json"), ("Alt-Svc", self.h3.alt_svc)],
                )
            )
        await writer.drain()


class ProxyProtocolFront(_Server):
    """An L4 front end with PROXY protocol, as the bundled cluster's nginx: each connection goes on to the gateway's proxy
    port, opened with a version 1 header that names ``client`` as its source, then is copied both ways.

    Args:
        gateway_port: The gateway's proxy port.
        client: The address the header claims; a client's datagrams are taken only from it.
    """

    def __init__(self, gateway_port: int, client: str = LOOPBACK) -> None:
        super().__init__()
        self._gateway_port = gateway_port
        self._client = client

    @property
    def address(self) -> tuple[str, int]:
        """Where clients dial it."""
        return LOOPBACK, self.port

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        gateway_reader, gateway_writer = await asyncio.open_connection(LOOPBACK, self._gateway_port)
        try:
            client_port = writer.get_extra_info("peername")[1]
            gateway_writer.write(f"PROXY TCP4 {self._client} {LOOPBACK} {client_port} {self.port}\r\n".encode())
            # A half-close passes on, so a client closing its control connection still ends its association.
            await asyncio.gather(_pump(reader, gateway_writer), _pump(gateway_reader, writer))
        finally:
            await _close(gateway_writer)

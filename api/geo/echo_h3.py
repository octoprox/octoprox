# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""``/echo`` over HTTP/3, so a gateway can check the exit of a vendor's UDP relay (see :mod:`api.geo.echo`).

It answers ``GET /echo[?nonce=]`` on a UDP port of its own as the TCP endpoint does, from the same IP databases. QUIC
carries no ``X-Forwarded-For``, so the peer is the client: a peer inside ``geo.echo.trusted_proxies`` is a balancer
that hid the client's address, and gets a 400 rather than its own address as the answer.

aioquic reads the certificate once, when the listener starts, so the server looks at the certificate and key files
once a minute and loads them again when either changed: a renewed certificate needs no restart.

The port is open to anyone, and with Retry off a handshake can come from a spoofed address. Connections that go quiet
are dropped after ``IDLE_TIMEOUT_SECONDS``, and past ``MAX_CONNECTIONS`` new ones are turned away for the cost of a
header read, so a flood of handshakes cannot use up the process's memory or its event loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
from collections import Counter
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qsl, urlsplit

import structlog
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.asyncio.server import QuicServer
from aioquic.buffer import Buffer  # type: ignore[attr-defined]
from aioquic.h3.connection import H3_ALPN, H3Connection
from aioquic.h3.events import HeadersReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import ConnectionTerminated, HandshakeCompleted, ProtocolNegotiated
from aioquic.quic.packet import QuicPacketType, pull_quic_header

from api.core.client_address import parse_trusted
from api.core.logging import error_text
from api.geo.echo import ALT_SVC_CLEAR, build_echo

if TYPE_CHECKING:
    from aioquic.asyncio.protocol import QuicStreamHandler
    from aioquic.h3.events import Headers
    from aioquic.quic.connection import NetworkAddress, QuicConnection
    from aioquic.quic.events import QuicEvent

    from api.core.config import Settings
    from api.geo.store import GeoDatabaseStore

logger = structlog.get_logger()

# How often, in seconds, the certificate and key files are looked at for a change.
CERTIFICATE_CHECK_SECONDS = 60.0
# How long a connection may go without a packet before it is dropped, in seconds: an echo takes one round trip within
# the gateway's 4 s, and aioquic's default of 60 s would let a flood of handshakes pile up.
IDLE_TIMEOUT_SECONDS = 10.0
# Connections held at once (about 110 KB each), past which new ones are turned away: a relay echo closes its own as
# soon as it is answered, so even bursts of new vendor sessions hold a few hundred.
MAX_CONNECTIONS = 1024
ECHO_PATH = "/echo"


class EchoH3Outcome(StrEnum):
    """How an HTTP/3 echo connection or request ended, as the server counts it."""

    SERVED = "served"
    HANDSHAKE_FAILED = "handshake_failed"
    TRUSTED_PEER = "trusted_peer"
    # A new connection's Initial packet turned away while the echo held MAX_CONNECTIONS.
    BUSY = "busy"


class EchoH3Protocol(QuicConnectionProtocol):
    """One QUIC connection to the echo: HTTP/3 once ``h3`` is negotiated, each request answered by its server."""

    def __init__(
        self,
        quic: QuicConnection,
        stream_handler: QuicStreamHandler | None = None,
        *,
        server: EchoH3Server,
    ) -> None:
        super().__init__(quic, stream_handler)
        self._server = server
        self._http: H3Connection | None = None
        self._handshake_completed = False
        server.connections += 1

    def quic_event_received(self, event: QuicEvent) -> None:
        """Start HTTP/3 on the negotiated protocol, count a handshake that never completed, and answer each request."""
        if isinstance(event, ProtocolNegotiated) and event.alpn_protocol in H3_ALPN:
            self._http = H3Connection(self._quic)
        elif isinstance(event, HandshakeCompleted):
            self._handshake_completed = True
        elif isinstance(event, ConnectionTerminated):
            self._server.connections -= 1
            if not self._handshake_completed:
                self._server.outcomes[EchoH3Outcome.HANDSHAKE_FAILED] += 1
        if self._http is None:
            return
        for http_event in self._http.handle_event(event):
            if isinstance(http_event, HeadersReceived) and not http_event.is_trailers:
                self._answer(self._http, http_event.stream_id, http_event.headers)

    def _answer(self, http: H3Connection, stream_id: int, headers: Headers) -> None:
        """Answer one request: the echo for ``GET /echo``, 405 for another method there, 404 elsewhere, 400 for a path
        that does not parse."""
        fields = dict(headers)
        extra: list[tuple[bytes, bytes]] = []
        try:
            target = urlsplit(fields.get(b":path", b"").decode("latin-1"))
        except ValueError:
            # Such as "//[", an unclosed IPv6 authority.
            target = None
        if target is None:
            status, body = 400, _detail("Bad Request")
        elif target.path != ECHO_PATH:
            status, body = 404, _detail("Not Found")
        elif fields.get(b":method") != b"GET":
            status, body = 405, _detail("Method Not Allowed")
            extra.append((b"allow", b"GET"))
        else:
            status, body = self._server.echo(self._quic.get_peer_address(), target.query)
        http.send_headers(
            stream_id,
            [
                (b":status", str(status).encode()),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"alt-svc", self._server.alt_svc.encode()),
                *extra,
            ],
        )
        http.send_data(stream_id, body, end_stream=True)


class EchoH3Server:
    """The HTTP/3 echo of one process over its IP databases: started and stopped by the node, its certificate kept fresh.

    Args:
        store: the databases the answers are placed with, the ones the process's TCP ``/echo`` reads.
    """

    def __init__(self, settings: Settings, store: GeoDatabaseStore | None) -> None:
        self._store = store
        self._host = settings.host
        # The UDP port it listens on.
        self.port = settings.geo_echo_http3_port
        self._cert_path = settings.geo_echo_http3_cert_path
        self._key_path = settings.geo_echo_http3_key_path
        self._trusted = parse_trusted(settings.geo_echo_trusted_proxies)
        self._alt_svc = settings.geo_echo_http3_alt_svc
        # Connections and requests by how they ended, for the metrics, and connections held now.
        self.outcomes: Counter[EchoH3Outcome] = Counter()
        self.connections = 0
        # The configuration every new connection reads its certificate from: loaded again in place on a change.
        self._configuration = QuicConfiguration(
            is_client=False, alpn_protocols=H3_ALPN, idle_timeout=IDLE_TIMEOUT_SECONDS
        )
        # The modification times of the certificate and key files as last loaded, or tried; None while unreadable.
        self._loaded_stamp: tuple[int, int] | None = None
        self._server: _EchoQuicServer | None = None
        self._watch: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        """Whether the listener is up."""
        return self._server is not None

    def counts(self) -> dict[str, int]:
        """Connections and requests since the server was made, by outcome, every outcome named."""
        return {outcome.value: self.outcomes[outcome] for outcome in EchoH3Outcome}

    @property
    def alt_svc(self) -> str:
        """The ``Alt-Svc`` every echo answer carries: ``h3`` with its max-age while the listener runs, else ``clear``."""
        return self._alt_svc if self.running else ALT_SVC_CLEAR

    async def start(self) -> None:
        """Load the certificate and key, listen on the UDP port, and start looking for a renewed certificate.

        Raises what a missing or unreadable file, or a port in use, raised.
        """
        stamp = self._file_stamp()
        self._configuration.load_cert_chain(self._cert_path, self._key_path)
        self._loaded_stamp = stamp
        # aioquic's serve(), with the server that turns new connections away past MAX_CONNECTIONS.
        _, self._server = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _EchoQuicServer(
                echo=self,
                configuration=self._configuration,
                create_protocol=partial(EchoH3Protocol, server=self),
                retry=False,
            ),
            local_addr=(self._host, self.port),
        )
        self._watch = asyncio.create_task(self._watch_certificate(), name="echo_h3_certificate")
        logger.info("HTTP/3 echo listening", port=self.port, alt_svc=self._alt_svc)

    async def stop(self) -> None:
        """Stop looking at the certificate, then close every connection and the socket; a second call does nothing."""
        watch, self._watch = self._watch, None
        if watch is not None:
            watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watch
        server, self._server = self._server, None
        if server is not None:
            server.close()

    def echo(self, peer: NetworkAddress | None, query: str) -> tuple[int, bytes]:
        """The status and JSON body of ``GET /echo`` from ``peer``: the TCP endpoint's answer, or a 400."""
        address = _peer_address(peer)
        if address is None:
            return 400, _detail("Could not determine the client address")
        if any(address in network for network in self._trusted):
            # A balancer in front: the address it hid is the one asked about, and QUIC has no header to carry it.
            self.outcomes[EchoH3Outcome.TRUSTED_PEER] += 1
            return 400, _detail(
                "The client address is hidden behind a trusted proxy, which HTTP/3 cannot see past"
            )
        # As the TCP endpoint reads a repeated query parameter: the last one.
        nonce = dict(parse_qsl(query)).get("nonce")
        self.outcomes[EchoH3Outcome.SERVED] += 1
        return 200, build_echo(str(address), self._store, nonce).model_dump_json(
            exclude_none=True
        ).encode()

    def reload_certificate(self) -> None:
        """Load the certificate and key again when either file changed since the last try; new connections present them.

        A pair that fails to load, or files that cannot be read, are logged once and the pair before kept.
        """
        try:
            stamp = self._file_stamp()
        except OSError as exc:
            if self._loaded_stamp is not None:
                logger.warning(
                    "HTTP/3 echo certificate unreadable, the one loaded kept", error=error_text(exc)
                )
            self._loaded_stamp = None
            return
        if stamp == self._loaded_stamp:
            return
        self._loaded_stamp = stamp
        try:
            self._configuration.load_cert_chain(self._cert_path, self._key_path)
        except Exception as exc:
            logger.warning(
                "HTTP/3 echo certificate not reloaded, the one before kept", error=error_text(exc)
            )
            return
        logger.info("HTTP/3 echo certificate reloaded", path=self._cert_path)

    async def _watch_certificate(self) -> None:
        """Look at the certificate and key files every ``CERTIFICATE_CHECK_SECONDS`` until stopped."""
        while True:
            await asyncio.sleep(CERTIFICATE_CHECK_SECONDS)
            self.reload_certificate()

    def _file_stamp(self) -> tuple[int, int]:
        """The modification times of the certificate and key files, in nanoseconds."""
        return os.stat(self._cert_path).st_mtime_ns, os.stat(self._key_path).st_mtime_ns


class _EchoQuicServer(QuicServer):
    """aioquic's server for the echo, which turns a new connection's Initial packets away while the echo holds
    ``MAX_CONNECTIONS``: a header read instead of a handshake and its state. Connections under way are served as ever."""

    def __init__(self, *, echo: EchoH3Server, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._echo = echo

    def datagram_received(self, data: bytes | str, addr: NetworkAddress) -> None:
        echo = self._echo
        if echo.connections >= MAX_CONNECTIONS and self._opens_connection(cast(bytes, data)):
            echo.outcomes[EchoH3Outcome.BUSY] += 1
            return
        super().datagram_received(data, addr)

    def _opens_connection(self, data: bytes) -> bool:
        """Whether ``data`` would start a connection: an Initial packet to a connection ID no connection of the server
        has (aioquic 1.9.3 keeps them in ``_protocols``)."""
        try:
            header = pull_quic_header(
                Buffer(data=data), host_cid_length=self._configuration.connection_id_length
            )
        except ValueError:
            return False
        return (
            header.packet_type == QuicPacketType.INITIAL
            and header.destination_cid not in self._protocols
        )


def _peer_address(
    peer: NetworkAddress | None,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The IP of a QUIC peer's address; an IPv4 one that a dual-stack socket mapped into IPv6 comes back as IPv4."""
    if peer is None:
        return None
    try:
        address = ipaddress.ip_address(peer[0])
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _detail(message: str) -> bytes:
    """An error body as the TCP endpoint's are written."""
    return json.dumps({"detail": message}, separators=(",", ":")).encode()

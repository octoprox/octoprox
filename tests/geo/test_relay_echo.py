# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for the echo over HTTP/3 through a vendor's SOCKS5 UDP relay.

An in-process HTTP/3 echo answers behind an in-test vendor: a SOCKS5 port that grants UDP ASSOCIATE through the codec,
and a loopback relay that resolves the name each datagram's header carries, as a vendor does, and answers under a
header naming the address the answer came from.
"""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from api.core import socks5
from api.core.config import Settings
from api.core.socks5 import AddressType, Method, Socks5Request
from api.core.vendor_udp import VendorAssociation, open_udp_association
from api.geo.alt_svc import AltSvcMemory
from api.geo.echo_h3 import EchoH3Server
from api.geo.relay_echo import RelayEchoClient, RelayEchoOutcome
from api.providers.sdk.descriptor import IpDiscoverySpec
from api.providers.sdk.sources import IpDiscoverer
from tests.geo.test_echo import http3_settings, write_certificate


class _Relay(asyncio.DatagramProtocol):
    """A vendor's UDP relay on loopback: each datagram's payload goes where its header says, the name resolved here,
    and each answer comes back to the client under a header naming where it came from; ``forwards`` False drops all."""

    def __init__(self, *, forwards: bool = True) -> None:
        self.forwards = forwards
        # What each client datagram's header named, and its raw address type.
        self.named: list[tuple[int, str, int]] = []
        self.transport: asyncio.DatagramTransport | None = None
        self.upstream: asyncio.DatagramTransport | None = None
        self._client: tuple[str, int] | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.DatagramTransport, transport)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        header = socks5.parse_udp_header(data)
        assert header is not None and header.frag == 0
        self.named.append((data[3], header.host, header.port))
        if not self.forwards or self.upstream is None:
            return
        self._client = addr
        self.upstream.sendto(
            data[header.length :], (socket.gethostbyname(header.host), header.port)
        )

    def answer(self, data: bytes, source: tuple[str, int]) -> None:
        """An answer from the destination, wrapped and sent to the client."""
        if self.transport is not None and self._client is not None:
            self.transport.sendto(socks5.udp_header(*source) + data, self._client)

    @property
    def port(self) -> int:
        assert self.transport is not None
        port: int = self.transport.get_extra_info("sockname")[1]
        return port


class _Upstream(asyncio.DatagramProtocol):
    """The relay's socket toward destinations, which hands their answers back to the relay."""

    def __init__(self, relay: _Relay) -> None:
        self._relay = relay

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._relay.answer(data, addr)


@dataclass
class _Vendor:
    """A vendor's SOCKS5 port granting UDP ASSOCIATE, its relay bound on the unspecified address, as Plainproxies' is."""

    relay: _Relay
    seen: list[tuple[str, str]] = field(default_factory=list)

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            assert await socks5.read_greeting(reader)
            writer.write(socks5.method_reply(Method.USERNAME_PASSWORD))
            self.seen.append(await socks5.read_credentials(reader))
            writer.write(socks5.auth_reply(True))
            await writer.drain()
            await Socks5Request.read(reader)
            writer.write(socks5.reply(socks5.Rep.SUCCEEDED, "0.0.0.0", self.relay.port))
            await writer.drain()
            await reader.read()
        finally:
            writer.close()


@dataclass
class _Setup:
    """An HTTP/3 echo on localhost, and a vendor association through whose relay it is reached."""

    echo: EchoH3Server
    relay: _Relay
    vendor: VendorAssociation
    certificate: Path

    @property
    def url(self) -> str:
        return f"https://localhost:{self.echo.port}/echo"

    @property
    def authority(self) -> tuple[str, int]:
        return "localhost", self.echo.port

    def client(self, trusting: Path | None = None) -> RelayEchoClient:
        """A client trusting the echo's certificate, or ``trusting``."""
        return RelayEchoClient(cadata=(trusting or self.certificate).read_bytes())


@pytest.fixture
async def through_relay(tmp_path: Path) -> AsyncIterator[Callable[..., Awaitable[_Setup]]]:
    """Starts the echo and a vendor, and opens a vendor association whose relay forwards (or not)."""
    cleanup: list[Any] = []

    async def start(*, forwards: bool = True) -> _Setup:
        loop = asyncio.get_running_loop()
        settings = Settings(_env_file=None, host="127.0.0.1", **http3_settings(tmp_path))  # type: ignore[call-arg]
        echo = EchoH3Server(settings, None)
        await echo.start()
        cleanup.append(echo.stop)
        relay_transport, relay = await loop.create_datagram_endpoint(
            lambda: _Relay(forwards=forwards), local_addr=("127.0.0.1", 0)
        )
        upstream, _ = await loop.create_datagram_endpoint(
            lambda: _Upstream(relay), local_addr=("127.0.0.1", 0)
        )
        relay.upstream = upstream
        vendor = _Vendor(relay)
        server = await asyncio.start_server(vendor.serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        association = await open_udp_association("127.0.0.1", port, "user-session-1", "secret")

        async def close() -> None:
            association.close()
            relay_transport.close()
            upstream.close()
            server.close()
            await server.wait_closed()

        cleanup.append(close)
        return _Setup(echo, relay, association, tmp_path / "echo.crt")

    yield start
    for stop in reversed(cleanup):
        await stop()


class TestRelayEchoClient:
    async def test_the_echo_answers_through_the_relay_as_over_tcp(
        self, through_relay: Callable[..., Awaitable[_Setup]]
    ) -> None:
        setup = await through_relay()
        client = setup.client()

        response = await client.get(setup.vendor, setup.url + "?nonce=n1", setup.authority, 5.0)

        assert response.status_code == 200 and response.extensions["http_version"] == b"HTTP/3"
        assert response.headers["content-type"] == "application/json"
        assert response.headers["alt-svc"] == f'h3=":{setup.echo.port}"; ma=3600'
        # The relay's own address is the exit the echo saw.
        body = response.json()
        assert (body["ip"], body["nonce"]) == ("127.0.0.1", "n1")
        assert str(response.request.url) == setup.url + "?nonce=n1"
        # Every datagram named the echo's authority by name, for the vendor to resolve.
        assert setup.relay.named and set(setup.relay.named) == {
            (AddressType.DOMAIN, "localhost", setup.echo.port)
        }
        assert client.outcomes == {RelayEchoOutcome.OK: 1}

    async def test_another_status_is_an_answer(
        self, through_relay: Callable[..., Awaitable[_Setup]]
    ) -> None:
        setup = await through_relay()
        client = setup.client()

        response = await client.get(
            setup.vendor, f"https://localhost:{setup.echo.port}/ip", setup.authority, 5.0
        )

        assert response.status_code == 404
        assert client.outcomes == {RelayEchoOutcome.ERROR_STATUS: 1}
        assert client.counts() == {
            "ok": 0,
            "error_status": 1,
            "handshake_failed": 0,
            "failed": 0,
            "timeout": 0,
        }

    async def test_a_certificate_it_cannot_verify_fails_the_handshake(
        self, through_relay: Callable[..., Awaitable[_Setup]], tmp_path: Path
    ) -> None:
        setup = await through_relay()
        stranger, _ = write_certificate(tmp_path, "stranger")
        client = setup.client(trusting=stranger)

        with pytest.raises(httpx.ConnectError, match="handshake"):
            await client.get(setup.vendor, setup.url, setup.authority, 5.0)

        assert client.outcomes == {RelayEchoOutcome.HANDSHAKE_FAILED: 1}

    async def test_a_relay_that_carries_nothing_times_out(
        self, through_relay: Callable[..., Awaitable[_Setup]]
    ) -> None:
        setup = await through_relay(forwards=False)
        client = setup.client()
        loop = asyncio.get_running_loop()
        started = loop.time()

        with pytest.raises(TimeoutError, match="within 0.3 seconds"):
            await client.get(setup.vendor, setup.url, setup.authority, 0.3)

        assert loop.time() - started < 2.0
        assert setup.relay.named  # the Initial went out at once
        assert client.outcomes == {RelayEchoOutcome.TIMEOUT: 1}


class TestDiscoveryThroughTheRelay:
    async def test_the_exit_is_read_and_the_answers_alt_svc_learned(
        self, through_relay: Callable[..., Awaitable[_Setup]]
    ) -> None:
        setup = await through_relay()
        client = setup.client()
        memory = AltSvcMemory()
        discoverer = IpDiscoverer(
            IpDiscoverySpec(url=setup.url, ip_path="ip"), alt_svc=memory, relay_echo=lambda: client
        )

        ip, place = await discoverer.discover_through_relay(
            setup.vendor, setup.authority, raise_upstream=True
        )

        assert (ip, place) == ("127.0.0.1", None)
        assert memory.h3_authority(setup.url, time.monotonic()) == setup.authority
        assert client.outcomes == {RelayEchoOutcome.OK: 1}

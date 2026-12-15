# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The proxy port behind a front end that sends PROXY protocol: every connection opens with a header, whose address
stands for the client's, and anything else is closed.

Real sockets, as in test_proxy_server_socks5: a listener on a free port with a stand-in router, and fake vendors. The
switch off, reading no header, is what every other listener test runs.
"""

import asyncio
import base64
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import structlog

from api.core import socks5
from api.core.proxy_protocol import V2_SIGNATURE, ProxyProtocolServer
from api.core.proxy_server import ProxyServer
from api.core.socks5 import Command, Method, Rep, Socks5Request
from api.core.udp_relay import AssociateRefusal, RelayUnavailableError, UdpAssociation, UdpRelay
from api.models.proxy import Proxy
from api.routing.inflight import InFlight
from tests.core.test_proxy_server_socks5 import (
    USERNAME,
    _closed,
    _HttpVendor,
    _router,
    _serving,
    _vendor_row,
)
from tests.gateway.doubles import QuietMetering

# What a front end sends for a client at 192.0.2.7, and for one it cannot tell.
CLIENT = ("192.0.2.7", 51234)
HEADER = b"PROXY TCP4 192.0.2.7 172.18.0.5 51234 8080\r\n"
UNKNOWN = b"PROXY UNKNOWN\r\n"
TOKEN = base64.b64encode(f"{USERNAME}:secret".encode()).decode()
CONNECT = f"CONNECT example.com:443 HTTP/1.1\r\nProxy-Authorization: Basic {TOKEN}\r\n\r\n".encode()
# A plain HTTP request without credentials: answered with the challenge, so its request line and headers were read.
PLAIN = b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n"
NO_HEADER_WARNING = "No PROXY protocol header on a proxy connection: is proxy_protocol on in nginx.conf, and was nginx recreated?"
HEADER_WHILE_OFF_WARNING = (
    "A PROXY protocol header arrived, but proxy.proxy_protocol.enabled is off"
)
# What an AWS NLB sends: a version 2 header (TCP over IPv4, for the same client), which the listener does not read.
V2_HEADER = (
    V2_SIGNATURE + b"\x21\x11\x00\x0c" + bytes([192, 0, 2, 7, 172, 18, 0, 5]) + b"\xc8\x22\x1f\x90"
)
V2_WARNING = (
    "The front end sent PROXY protocol version 2, which the gateway does not read: only version 1 is read, as the "
    "bundled nginx sends it. A balancer that sends only version 2, such as an AWS NLB, needs proxy protocol off on the "
    "gateways and on the balancer"
)


class _RecordingRelay(UdpRelay):
    """A relay that notes whose datagrams each association would take, then has no port free."""

    def __init__(self) -> None:
        super().__init__()
        self.clients: list[str] = []

    async def associate(
        self, local_host: str, client_host: str, client_port: int = 0
    ) -> UdpAssociation:
        self.clients.append(client_host)
        raise RelayUnavailableError(AssociateRefusal.NO_PORT)


@pytest.fixture
async def listen() -> AsyncIterator[Callable[..., Awaitable[ProxyServer]]]:
    servers: list[ProxyServer] = []
    inflight = InFlight()

    async def start(
        proxy: Proxy | None = None,
        *,
        front_end: bool = True,
        timeout: float = 30.0,
        udp_relay: UdpRelay | None = None,
    ) -> ProxyServer:
        listener = ProxyProtocolServer if front_end else ProxyServer
        server = listener(
            _router(proxy),
            QuietMetering(inflight),
            host="127.0.0.1",
            port=0,
            timeout=timeout,
            udp_relay=udp_relay,
        )
        await server.start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        await server.stop()
    assert inflight.total == 0


async def _send(
    server: ProxyServer, data: bytes
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    writer.write(data)
    await writer.drain()
    return reader, writer


async def _answer(server: ProxyServer, data: bytes) -> bytes:
    """Everything the listener sends back before it closes the connection."""
    reader, writer = await _send(server, data)
    answer = await asyncio.wait_for(reader.read(), 5)
    await _closed(writer)
    return answer


async def _socks5_request(
    server: ProxyServer, opening: bytes, cmd: int, host: str, port: int
) -> socks5.Socks5Reply:
    """A SOCKS5 client behind ``opening``: greeted, authenticated and its one request answered."""
    reader, writer = await _send(server, opening + socks5.greeting())
    assert await socks5.read_method(reader) == Method.USERNAME_PASSWORD
    writer.write(socks5.credentials(USERNAME, "secret"))
    assert await socks5.read_auth_status(reader) == socks5.AUTH_SUCCESS
    writer.write(Socks5Request(cmd, host, port).to_bytes())
    reply = await asyncio.wait_for(socks5.read_reply(reader), 5)
    await _closed(writer)
    return reply


def _events(logs: list[dict[str, Any]], level: str) -> list[str]:
    return [entry["event"] for entry in logs if entry["log_level"] == level]


class TestServed:
    async def test_an_http_connect_after_a_header_tunnels_and_names_the_client(
        self, listen: Any
    ) -> None:
        async with _serving(_HttpVendor()) as vendor:
            server = await listen(_vendor_row(vendor.port))
            with structlog.testing.capture_logs() as logs:
                reader, writer = await _send(server, HEADER + CONNECT)
                assert (
                    await reader.readuntil(b"\r\n\r\n")
                    == b"HTTP/1.1 200 Connection Established\r\n\r\n"
                )
                writer.write(b"ping")
                assert await reader.readexactly(4) == b"ping"
                await _closed(writer)
        assert vendor.targets == ["example.com:443"]
        (connected,) = [entry for entry in logs if entry["event"] == "New client connection"]
        assert connected["client_addr"] == CLIENT and connected["front_addr"][0] == "127.0.0.1"
        (authenticated,) = [entry for entry in logs if entry["event"] == "Authenticated project"]
        assert authenticated["client_addr"] == CLIENT

    @pytest.mark.parametrize(
        "header", [HEADER, b"PROXY TCP6 2001:db8::7 2001:db8::1 51234 8080\r\n", UNKNOWN]
    )
    async def test_plain_http_after_a_header_is_read_as_today(
        self, listen: Any, header: bytes
    ) -> None:
        server = await listen()
        assert (await _answer(server, header + PLAIN)).startswith(
            b"HTTP/1.1 407 Proxy Authentication Required"
        )

    async def test_a_socks5_connect_after_a_header(self, listen: Any) -> None:
        async with _serving(_HttpVendor()) as vendor:
            server = await listen(_vendor_row(vendor.port))
            reply = await _socks5_request(server, HEADER, Command.CONNECT, "example.com", 443)
        assert reply.rep == Rep.SUCCEEDED
        assert vendor.targets == ["example.com:443"]

    @pytest.mark.parametrize(
        ("header", "client"), [(HEADER, CLIENT[0]), (UNKNOWN, "127.0.0.1")], ids=["tcp4", "unknown"]
    )
    async def test_an_associate_takes_datagrams_from_the_headers_address_or_for_unknown_the_peers(
        self, listen: Any, header: bytes, client: str
    ) -> None:
        relay = _RecordingRelay()
        server = await listen(_vendor_row(1), udp_relay=relay)
        reply = await _socks5_request(server, header, Command.UDP_ASSOCIATE, "0.0.0.0", 0)
        assert reply.rep == Rep.GENERAL_FAILURE
        assert relay.clients == [client]


class TestClosed:
    @pytest.mark.parametrize(
        "opening",
        [
            socks5.greeting(),
            CONNECT,
            PLAIN,
            b"POST http://example.com/" + b"a" * 200 + b" HTTP/1.1\r\n\r\n",
            b"\r\n" + PLAIN,
        ],
        ids=["socks5", "connect", "plain_http", "long_post", "blank_line_then_plain_http"],
    )
    async def test_without_a_header_nothing_is_answered_and_the_front_end_is_warned_of_once_a_minute(
        self, listen: Any, opening: bytes
    ) -> None:
        server = await listen()
        with structlog.testing.capture_logs() as logs:
            assert await _answer(server, opening) == b""
            assert await _answer(server, opening) == b""
        assert _events(logs, "warning") == [NO_HEADER_WARNING]
        assert all(entry["event"] != "New client connection" for entry in logs)

    async def test_a_version_2_header_is_closed_and_warned_of_once_a_minute_with_a_warning_of_its_own(
        self, listen: Any
    ) -> None:
        """Not the nginx.conf question: an AWS NLB sends only version 2, and its fix is proxy protocol off."""
        server = await listen()
        with structlog.testing.capture_logs() as logs:
            for opening in (V2_HEADER + CONNECT, V2_HEADER + socks5.greeting(), PLAIN):
                assert await _answer(server, opening) == b""
        assert _events(logs, "warning") == [V2_WARNING, NO_HEADER_WARNING]
        assert all(entry["event"] != "New client connection" for entry in logs)

    async def test_a_close_within_a_version_2_signature_is_closed_with_a_debug_line(
        self, listen: Any
    ) -> None:
        server = await listen()
        with structlog.testing.capture_logs() as logs:
            reader, writer = await _send(server, V2_SIGNATURE[:6])
            writer.write_eof()
            assert await asyncio.wait_for(reader.read(), 5) == b""
            await _closed(writer)
        assert _events(logs, "debug") == ["Malformed PROXY protocol header"]
        assert _events(logs, "warning") == []

    @pytest.mark.parametrize(
        "header",
        [
            b"PROXY TCP4 192.0.2.7 172.18.0.5 51234\r\n",
            b"PROXY TCP4 192.0.2.7 172.18.0.5 51234 8080\n",
            b"PROXY TCP6 ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff 65535 65535    \r\n",
            b"PROXY TCP4 192.0.2.7",
        ],
        ids=["malformed", "bare_lf", "over_107_bytes", "cut_short"],
    )
    async def test_a_broken_header_is_closed_with_a_debug_line(
        self, listen: Any, header: bytes
    ) -> None:
        server = await listen()
        with structlog.testing.capture_logs() as logs:
            reader, writer = await _send(server, header + socks5.greeting())
            writer.write_eof()
            assert await asyncio.wait_for(reader.read(), 5) == b""
            await _closed(writer)
        assert _events(logs, "debug") == ["Malformed PROXY protocol header"]
        assert _events(logs, "warning") == []

    @pytest.mark.parametrize(
        "opening",
        [b"", b"PROXY TCP4 192.0.2.7", V2_SIGNATURE[:6]],
        ids=["silent", "partial", "partial_version_2"],
    )
    async def test_no_complete_header_within_the_connection_timeout_is_closed(
        self, listen: Any, opening: bytes
    ) -> None:
        server = await listen(timeout=0.3)
        with structlog.testing.capture_logs() as logs:
            reader, writer = await _send(server, opening)
            started = time.monotonic()
            assert await asyncio.wait_for(reader.read(), 5) == b""
            assert 0.25 <= time.monotonic() - started < 2
            await _closed(writer)
        assert _events(logs, "debug") == ["No PROXY protocol header within the connection timeout"]

    async def test_a_close_before_any_byte_is_closed_quietly(self, listen: Any) -> None:
        """As a balancer's port check does."""
        server = await listen()
        with structlog.testing.capture_logs() as logs:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            writer.write_eof()
            assert await asyncio.wait_for(reader.read(), 5) == b""
            await _closed(writer)
        assert logs == []


class TestProxyMethod:
    """Method ``PROXY`` is refused before its headers are read, which would be the client's real request."""

    @pytest.mark.parametrize(
        "request_after", [CONNECT, PLAIN, socks5.greeting()], ids=["connect", "plain", "socks5"]
    )
    async def test_a_header_to_a_listener_with_the_switch_off_is_answered_400_at_once_and_warned_of(
        self, listen: Any, request_after: bytes
    ) -> None:
        """nginx sends one, but the gateways run an old compose file; a SOCKS5 client behind it lands here too."""
        server = await listen(_vendor_row(1), front_end=False)
        with structlog.testing.capture_logs() as logs:
            for _ in range(2):
                assert await _answer(server, HEADER + request_after) == (
                    b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n"
                )
        assert _events(logs, "warning") == [HEADER_WHILE_OFF_WARNING]
        server._router.get_project_by_username.assert_not_called()

    async def test_a_clients_own_header_after_the_front_ends_is_answered_400_without_a_warning(
        self, listen: Any
    ) -> None:
        server = await listen(_vendor_row(1))
        with structlog.testing.capture_logs() as logs:
            answer = await _answer(server, HEADER + HEADER + CONNECT)
        assert answer == b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n"
        assert _events(logs, "warning") == []
        server._router.get_project_by_username.assert_not_called()

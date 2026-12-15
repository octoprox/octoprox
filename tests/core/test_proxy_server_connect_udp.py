# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""CONNECT-UDP (RFC 9298) on the proxy port: answered 501 with a Proxy-Status, counted, and closed, with no vendor asked
and nothing for the failure log. Told apart by its Upgrade header alone.

A real listener whose router would hand every request a recording HTTP vendor, so a request that slipped through would
show there.
"""

import asyncio
import base64
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

from api.core.proxy_server import ProxyServer, is_connect_udp
from api.core.signals import request_completed, request_failed, request_rejected
from api.models.project import Project
from api.models.proxy import Proxy, ProxyProtocol
from api.routing.inflight import InFlight
from api.routing.router import Router
from tests.gateway.doubles import QuietMetering

PROJECT = Project(name="Scraping", username="proj", password="secret")
AUTH = (
    "Proxy-Authorization: Basic "
    + base64.b64encode(b"proj-sessid-s1-cc-us:secret").decode()
    + "\r\n"
)
PROXY_STATUS = 'octoprox; error=http_request_denied; details="CONNECT-UDP is not supported"'


class _Vendor:
    """An upstream HTTP proxy that records each request head it is sent and answers it 200."""

    def __init__(self) -> None:
        self.requests: list[bytes] = []
        self.server: asyncio.Server | None = None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = b""
        while (line := await reader.readline()) not in (b"\r\n", b"\n", b""):
            head += line
        self.requests.append(head)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()

    @property
    def port(self) -> int:
        assert self.server is not None
        port: int = self.server.sockets[0].getsockname()[1]
        return port


class _Signals:
    """The listener's request signals, received while a test runs."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def completed(self, _sender: object, **_: Any) -> None:
        self.sent.append("completed")

    async def failed(self, _sender: object, **_: Any) -> None:
        self.sent.append("failed")

    async def rejected(self, _sender: object, **_: Any) -> None:
        self.sent.append("rejected")


@pytest.fixture
async def vendor() -> AsyncIterator[_Vendor]:
    recording = _Vendor()
    recording.server = await asyncio.start_server(recording._serve, "127.0.0.1", 0)
    yield recording
    recording.server.close()
    await recording.server.wait_closed()


@pytest.fixture
def signals() -> Iterator[_Signals]:
    received = _Signals()
    request_completed.connect(received.completed)
    request_failed.connect(received.failed)
    request_rejected.connect(received.rejected)
    yield received
    request_completed.disconnect(received.completed)
    request_failed.disconnect(received.failed)
    request_rejected.disconnect(received.rejected)


@pytest.fixture
async def server(vendor: _Vendor) -> AsyncIterator[ProxyServer]:
    router = MagicMock(spec=Router)
    router.get_project_by_username.side_effect = lambda u: (
        PROJECT if u == PROJECT.username else None
    )
    router.get_project.return_value = PROJECT
    router.select_proxy_for_project.return_value = Proxy(
        host="127.0.0.1", port=vendor.port, protocol=ProxyProtocol.HTTP, connector_id="connector-1"
    )
    router.are_all_proxies_quarantined.return_value = False
    router.traffic_limit_status.return_value = None
    router.avoided_site.return_value = None
    router.reserved_by.return_value = []
    inflight = InFlight()
    listener = ProxyServer(router, QuietMetering(inflight), host="127.0.0.1", port=0, timeout=5)
    await listener.start()
    yield listener
    await listener.stop()
    assert inflight.total == 0


@pytest.fixture
def exchange(server: ProxyServer) -> Callable[[str], Awaitable[bytes]]:
    async def send(request: str) -> bytes:
        """Send ``request`` with more bytes behind it, as a capsule would be, and read until the listener closes."""
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(request.encode() + b"\x00\x05hello")
        await writer.drain()
        response = await asyncio.wait_for(reader.read(), timeout=5)
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        return response

    return send


def _head(response: bytes) -> tuple[str, dict[str, str], bytes]:
    """The status line, the headers by lowercase name, and the body of a response."""
    head, _, body = response.partition(b"\r\n\r\n")
    status_line, *lines = head.decode().split("\r\n")
    return (
        status_line,
        {name.lower(): value.strip() for name, value in (line.split(":", 1) for line in lines)},
        body,
    )


REQUESTS = {
    "origin form": (
        "GET /.well-known/masque/udp/192.0.2.6/443/ HTTP/1.1\r\nHost: gateway.example\r\n"
        f"Connection: Upgrade\r\nUpgrade: connect-udp\r\nCapsule-Protocol: ?1\r\n{AUTH}\r\n"
    ),
    "absolute form": (
        "GET http://gateway.example:8080/.well-known/masque/udp/www.example.com/443/ HTTP/1.1\r\n"
        f"Host: gateway.example:8080\r\nConnection: Upgrade\r\nUpgrade: connect-udp\r\n{AUTH}\r\n"
    ),
    "upgrade in mixed case": (
        "GET /proxy?h=www.example.com&p=443 HTTP/1.1\r\nHost: gateway.example\r\n"
        f"Connection: Upgrade\r\nUpgrade: Connect-UDP\r\n{AUTH}\r\n"
    ),
    "upgrade in a list": (
        "GET http://gateway.example/udp/www.example.com/443 HTTP/1.1\r\nHost: gateway.example\r\n"
        f"Connection: Upgrade\r\nUpgrade: websocket, connect-udp\r\n{AUTH}\r\n"
    ),
}


class TestRefused:
    @pytest.mark.parametrize("form", list(REQUESTS))
    async def test_is_answered_501_counted_and_closed_without_a_vendor(
        self,
        form: str,
        server: ProxyServer,
        vendor: _Vendor,
        signals: _Signals,
        exchange: Callable[[str], Awaitable[bytes]],
    ) -> None:
        response = await exchange(REQUESTS[form])

        # One answer, then the listener closed: the bytes behind the request were never read as a second one.
        status_line, headers, body = _head(response)
        assert status_line == "HTTP/1.1 501 Not Implemented (CONNECT-UDP is not supported)"
        assert headers["proxy-status"] == PROXY_STATUS
        assert headers["connection"] == "close"
        assert body == b"CONNECT-UDP is not supported"
        assert server.connect_udp_refused == 1
        server._router.select_proxy_for_project.assert_not_called()  # type: ignore[attr-defined]
        assert vendor.requests == []
        assert signals.sent == []

    async def test_without_credentials_the_407_comes_first_and_nothing_counts(
        self, server: ProxyServer, exchange: Callable[[str], Awaitable[bytes]]
    ) -> None:
        response = await exchange(REQUESTS["origin form"].replace(AUTH, ""))

        assert response.startswith(b"HTTP/1.1 407 ")
        assert server.connect_udp_refused == 0


FORWARDED = {
    "plain get": "GET http://www.example.com/ HTTP/1.1\r\nHost: www.example.com\r\n",
    # CONNECT-UDP is always a GET: another method for the template's path is an ordinary request.
    "post for the template path": (
        "POST http://www.example.com/.well-known/masque/udp/192.0.2.6/443/ HTTP/1.1\r\nHost: www.example.com\r\n"
        "Content-Length: 0\r\n"
    ),
    # CONNECT-UDP always carries its Upgrade: a GET for the template's path without it is a request to some site.
    "get for the template path in origin form": (
        "GET /.well-known/masque/udp/192.0.2.6/443/ HTTP/1.1\r\nHost: www.example.com\r\n"
    ),
    "get for the template path in absolute form": (
        "GET http://www.example.com/.well-known/masque/udp/192.0.2.6/443/ HTTP/1.1\r\nHost: www.example.com\r\n"
    ),
}


class TestForwarded:
    @pytest.mark.parametrize("form", list(FORWARDED))
    async def test_goes_to_the_vendor_uncounted(
        self,
        form: str,
        server: ProxyServer,
        vendor: _Vendor,
        exchange: Callable[[str], Awaitable[bytes]],
    ) -> None:
        response = await exchange(f"{FORWARDED[form]}{AUTH}\r\n")

        assert response.startswith(b"HTTP/1.1 200 OK")
        assert len(vendor.requests) == 1
        assert server.connect_udp_refused == 0


class TestRecognised:
    @pytest.mark.parametrize(
        ("method", "upgrade"),
        [
            ("GET", "connect-udp"),
            ("GET", "CONNECT-UDP"),
            ("GET", "h2c, Connect-Udp"),
            ("get", "connect-udp"),
        ],
    )
    def test_by_its_upgrade_token(self, method: str, upgrade: str) -> None:
        assert is_connect_udp(method, {"upgrade": upgrade})

    @pytest.mark.parametrize(
        ("method", "upgrade"),
        [
            ("GET", ""),
            ("GET", "websocket"),
            ("GET", "connect-udp-extended"),
            # Only a GET upgrades; CONNECT here is the TCP tunnel.
            ("POST", "connect-udp"),
            ("CONNECT", "connect-udp"),
        ],
    )
    def test_not_by_anything_else(self, method: str, upgrade: str) -> None:
        assert not is_connect_udp(method, {"upgrade": upgrade} if upgrade else {})

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""SOCKS5 on the proxy port: the first byte picks the front end, and a SOCKS5 CONNECT runs an HTTP CONNECT's chain.

Real sockets throughout: a listener with a stand-in router, metering without Redis, and fake vendors speaking HTTP
CONNECT or SOCKS5 (through the codec under test).
"""

import asyncio
import base64
import contextlib
import socket
import ssl
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.core import proxy_server, socks5
from api.core.failure_log import RequestFailure
from api.core.mitm.handler import MitmHandler
from api.core.proxy_server import (
    ASSOCIATE_SETUP_SECONDS,
    VENDOR_ASSOCIATE_RESERVE_SECONDS,
    ProxyServer,
)
from api.core.signals import request_completed, request_failed, request_rejected
from api.core.socks5 import Command, Method, Rep, Socks5Reply, Socks5Request
from api.core.stats import HOST_HTTP3, FailureKind
from api.core.timing import Step
from api.core.tls_cert_manager import TLSCertManager
from api.core.udp_relay import AssociateRefusal, DropReason, UdpRelay
from api.gateway.metering import RequestMetering
from api.geo.verifier import RELAY_ECHO_SECONDS, ExitDecision, RelayEchoFailedError
from api.models.connector import RoutingConfig
from api.models.location import LocationTarget
from api.models.project import MitmMode, Project
from api.models.proxy import Proxy, ProxyProtocol
from api.routing.inflight import InFlight
from api.routing.router import AvoidedSite, Router, UdpEndpoint
from tests.core.test_udp_relay import RESOLVER_HEADER, dns_answer
from tests.gateway.doubles import MeterRequest, QuietMetering, RecordingMetering

PROJECT = Project(name="Scraping", username="proj", password="secret")
INTERCEPTING = Project(
    name="Intercepting", username="proj", password="secret", tls_mitm_mode=MitmMode.PLAIN
)
USERNAME = "proj-sessid-s1-cc-us"


@dataclass
class _Published:
    """What the listener published while a test ran."""

    completed: list[dict[str, Any]] = field(default_factory=list)
    failures: list[RequestFailure] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    # Whether each rejection counted as demand.
    demand: list[bool] = field(default_factory=list)

    async def on_completed(self, _sender: object, **kwargs: Any) -> None:
        self.completed.append(kwargs)

    async def on_failed(self, _sender: object, failure: RequestFailure, **_: Any) -> None:
        self.failures.append(failure)

    async def on_rejected(
        self, _sender: object, reason: str, demand: bool = True, **_: Any
    ) -> None:
        self.rejected.append(reason)
        self.demand.append(demand)


@pytest.fixture
def publish() -> Iterator[_Published]:
    published = _Published()
    request_completed.connect(published.on_completed)
    request_failed.connect(published.on_failed)
    request_rejected.connect(published.on_rejected)
    yield published
    request_completed.disconnect(published.on_completed)
    request_failed.disconnect(published.on_failed)
    request_rejected.disconnect(published.on_rejected)


def _router(proxy: Proxy | None, project: Project = PROJECT) -> MagicMock:
    router = MagicMock(spec=Router)
    router.get_project_by_username.side_effect = lambda u: (
        project if u == project.username else None
    )
    router.select_proxy_for_project.return_value = proxy
    router.are_all_proxies_quarantined.return_value = False
    router.traffic_limit_status.return_value = None
    router.avoided_site.return_value = None
    router.reserved_by.return_value = []
    router.has_udp_connector.return_value = True
    router.held_without_udp.return_value = None
    router.takes_udp.return_value = True
    router.udp_domain_filter.return_value = None
    return router


def _vendor_row(port: int, protocol: ProxyProtocol = ProxyProtocol.HTTP) -> Proxy:
    return Proxy(
        host="127.0.0.1",
        port=port,
        protocol=protocol,
        username="vendor-user",
        password="vendor-secret",
        connector_id="connector-1",
    )


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
    return port


@pytest.fixture
def inflight() -> InFlight:
    return InFlight()


@pytest.fixture
async def listen(inflight: InFlight) -> AsyncIterator[Callable[..., Awaitable[ProxyServer]]]:
    servers: list[ProxyServer] = []

    async def start(
        proxy: Proxy | None,
        *,
        project: Project = PROJECT,
        timeout: float = 30.0,
        exit_verifier: Any = None,
        mitm_handler: MitmHandler | None = None,
        udp_relay: UdpRelay | None = None,
        meters: RequestMetering | None = None,
    ) -> ProxyServer:
        server = ProxyServer(
            _router(proxy, project),
            meters or QuietMetering(inflight),
            host="127.0.0.1",
            port=0,
            timeout=timeout,
            exit_verifier=exit_verifier,
            mitm_handler=mitm_handler,
            udp_relay=udp_relay,
        )
        await server.start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        await server.stop()
    # Whatever happened to the request, its meter was finished.
    assert inflight.total == 0


async def _socks_connect(
    server: ProxyServer,
    host: str = "example.com",
    port: int = 443,
    *,
    username: str = USERNAME,
    password: str = "secret",
    cmd: int = Command.CONNECT,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, Socks5Reply]:
    """A SOCKS5 client through greeting, auth and one request; the open connection and the listener's reply."""
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    writer.write(socks5.greeting())
    assert await socks5.read_method(reader) == Method.USERNAME_PASSWORD
    writer.write(socks5.credentials(username, password))
    assert await socks5.read_auth_status(reader) == socks5.AUTH_SUCCESS
    writer.write(Socks5Request(cmd, host, port).to_bytes())
    reply = await asyncio.wait_for(socks5.read_reply(reader), 5)
    return reader, writer, reply


async def _refused_with(server: ProxyServer, host: str = "example.com", **kwargs: Any) -> int:
    """The reply code a request is refused with; the listener then closes the connection."""
    reader, writer, reply = await _socks_connect(server, host, **kwargs)
    assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    return reply.rep


async def _closed(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()


@dataclass
class _HttpVendor:
    """An upstream HTTP proxy: answers each CONNECT with ``answer`` (never, when None), then echoes the tunnel."""

    answer: bytes | None = b"HTTP/1.1 200 Connection established\r\n\r\n"
    targets: list[str] = field(default_factory=list)
    port: int = 0

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.targets.append((await reader.readline()).decode().split(" ")[1])
        while (await reader.readline()) not in (b"\r\n", b""):
            pass
        if self.answer is None:
            await reader.read()
            return
        writer.write(self.answer)
        await writer.drain()
        if self.answer.startswith(b"HTTP/1.1 200"):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        writer.close()


@dataclass
class _SocksVendor:
    """An upstream SOCKS5 proxy speaking through the codec: refuses with ``rep`` (or the credentials), else echoes."""

    rep: Rep = Rep.SUCCEEDED
    accept_credentials: bool = True
    seen: list[tuple[str, str, Socks5Request]] = field(default_factory=list)
    port: int = 0

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        assert await socks5.read_greeting(reader)
        writer.write(socks5.method_reply(Method.USERNAME_PASSWORD))
        username, password = await socks5.read_credentials(reader)
        writer.write(socks5.auth_reply(self.accept_credentials))
        if not self.accept_credentials:
            await writer.drain()
            writer.close()
            return
        request = await Socks5Request.read(reader)
        self.seen.append((username, password, request))
        writer.write(socks5.reply(self.rep, "127.0.0.1", 1080))
        await writer.drain()
        if self.rep is Rep.SUCCEEDED:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        writer.close()


@contextlib.asynccontextmanager
async def _serving(vendor: Any) -> AsyncIterator[Any]:
    server = await asyncio.start_server(vendor.serve, "127.0.0.1", 0)
    vendor.port = server.sockets[0].getsockname()[1]
    try:
        yield vendor
    finally:
        server.close()


class TestDispatch:
    async def test_http_clients_are_answered_byte_for_byte_as_before(
        self, listen: Any, publish: _Published
    ) -> None:
        server = await listen(None)
        body = b"Valid project credentials required in Proxy-Authorization header"
        challenge = (
            b"HTTP/1.1 407 Proxy Authentication Required (Valid project credentials required in Proxy-Authorization"
            b' header)\r\nContent-Length: 64\r\nProxy-Authenticate: Basic realm="Proxy"\r\n\r\n'
            + body
        )
        for request, answer in [
            (b"CONNECT example.com:443 HTTP/1.1\r\n\r\n", challenge),
            (b"GET http://example.com/ HTTP/1.1\r\n\r\n", challenge),
            (b"NONSENSE\r\n", b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n"),
        ]:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            writer.write(request)
            assert await asyncio.wait_for(reader.read(), 5) == answer
            await _closed(writer)

    async def test_an_http_connect_still_tunnels(self, listen: Any, publish: _Published) -> None:
        async with _serving(_HttpVendor()) as vendor:
            server = await listen(_vendor_row(vendor.port))
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            token = base64.b64encode(f"{USERNAME}:secret".encode()).decode()
            writer.write(
                f"CONNECT example.com:443 HTTP/1.1\r\nProxy-Authorization: Basic {token}\r\n\r\n".encode()
            )
            assert (
                await reader.readuntil(b"\r\n\r\n")
                == b"HTTP/1.1 200 Connection Established\r\n\r\n"
            )
            writer.write(b"ping")
            assert await reader.readexactly(4) == b"ping"
            await _closed(writer)
        assert vendor.targets == ["example.com:443"]

    async def test_a_client_that_closes_before_saying_anything(self, listen: Any) -> None:
        server = await listen(None)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write_eof()
        assert await asyncio.wait_for(reader.read(), 5) == b""
        await _closed(writer)


class TestHandshake:
    async def test_a_client_offering_no_username_password_is_refused(
        self, listen: Any, publish: _Published
    ) -> None:
        server = await listen(None)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(socks5.greeting((Method.NO_AUTH,)))
        assert await asyncio.wait_for(reader.read(), 5) == b"\x05\xff"
        await _closed(writer)
        assert publish.failures == [] and publish.rejected == []

    @pytest.mark.parametrize(
        ("username", "password"), [(USERNAME, "wrong"), ("someone-else", "secret")]
    )
    async def test_bad_credentials_are_refused_and_not_logged(
        self, listen: Any, publish: _Published, username: str, password: str
    ) -> None:
        server = await listen(None)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(socks5.greeting() + socks5.credentials(username, password))
        assert await asyncio.wait_for(reader.read(), 5) == b"\x05\x02\x01\x01"
        await _closed(writer)
        assert publish.failures == [] and publish.rejected == []
        server._router.select_proxy_for_project.assert_not_called()

    async def test_a_stalled_greeting_is_closed_after_the_connection_timeout(
        self, listen: Any
    ) -> None:
        server = await listen(None, timeout=0.3)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(b"\x05\x01")
        started = time.monotonic()
        assert await asyncio.wait_for(reader.read(), 5) == b""
        assert 0.25 <= time.monotonic() - started < 2
        await _closed(writer)

    async def test_greeting_credentials_and_request_share_one_deadline(self, listen: Any) -> None:
        """A client trickling each step just inside the timeout is still closed once the timeout has passed in all."""
        server = await listen(None, timeout=0.5)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        started = time.monotonic()
        writer.write(socks5.greeting())
        assert await socks5.read_method(reader) == Method.USERNAME_PASSWORD
        await asyncio.sleep(0.3)
        writer.write(socks5.credentials(USERNAME, "secret"))
        assert await socks5.read_auth_status(reader) == socks5.AUTH_SUCCESS
        # No request: a deadline per step would hold the connection until 0.8 s.
        assert await asyncio.wait_for(reader.read(), 5) == b""
        assert time.monotonic() - started < 0.75
        await _closed(writer)


class TestConnect:
    async def test_through_an_http_vendor(self, listen: Any, publish: _Published) -> None:
        async with _serving(_HttpVendor()) as vendor:
            server = await listen(_vendor_row(vendor.port))
            reader, writer, reply = await _socks_connect(server)
            assert reply == Socks5Reply(Rep.SUCCEEDED, "0.0.0.0", 0)
            writer.write(b"hello")
            assert await reader.readexactly(5) == b"hello"
            await _closed(writer)
            await asyncio.wait_for(_until(lambda: publish.completed), 5)

        assert vendor.targets == ["example.com:443"]
        (completed,) = publish.completed
        assert completed["success"] is True and completed["target_host"] == "example.com"
        assert completed["location"].key == "US"
        assert publish.failures == []
        kwargs = server._router.select_proxy_for_project.await_args
        assert kwargs.args[:3] == (PROJECT.id, "s1", "example.com")

    @pytest.mark.parametrize("host", ["203.0.113.7", "2001:db8::7"])
    async def test_an_address_target_reaches_the_vendor_as_sent(
        self, listen: Any, host: str
    ) -> None:
        async with _serving(_HttpVendor()) as vendor:
            server = await listen(_vendor_row(vendor.port))
            _reader, writer, reply = await _socks_connect(server, host)
            await _closed(writer)
        assert reply.rep == Rep.SUCCEEDED
        assert vendor.targets == [f"[{host}]:443" if ":" in host else f"{host}:443"]

    async def test_through_a_socks5_vendor(self, listen: Any, publish: _Published) -> None:
        async with _serving(_SocksVendor()) as vendor:
            server = await listen(_vendor_row(vendor.port, ProxyProtocol.SOCKS5))
            reader, writer, reply = await _socks_connect(server)
            assert reply.rep == Rep.SUCCEEDED
            writer.write(b"hello")
            assert await reader.readexactly(5) == b"hello"
            await _closed(writer)

        ((username, password, request),) = vendor.seen
        assert (username, password) == ("vendor-user", "vendor-secret")
        assert (request.cmd, request.host, request.port) == (Command.CONNECT, "example.com", 443)


async def _until(condition: Callable[[], object]) -> None:
    while not condition():
        await asyncio.sleep(0.01)


def _verifier(decision: ExitDecision) -> MagicMock:
    """An exit verifier deciding every TCP check as ``decision``, with an echo that advertises no HTTP/3."""
    verifier = MagicMock()
    verifier.applies.return_value = True
    verifier.h3_authority.return_value = None

    async def verify(*_args: Any, **_kwargs: Any) -> ExitDecision:
        return decision

    verifier.verify.side_effect = verify
    return verifier


class TestRefusals:
    """Each refusal's reply code, and whether the failure log gets it, as for an HTTP client."""

    async def test_no_proxy(self, listen: Any, publish: _Published) -> None:
        server = await listen(None)
        assert await _refused_with(server) == Rep.NOT_ALLOWED
        (failure,) = publish.failures
        assert (failure.kind, failure.status) == (FailureKind.NO_PROXY_AVAILABLE, 502)
        assert (failure.method, failure.target, failure.session_id, failure.location) == (
            "CONNECT",
            "example.com:443",
            "s1",
            "US",
        )
        assert publish.rejected == ["no_proxy_available"]

    async def test_every_proxy_quarantined(self, listen: Any, publish: _Published) -> None:
        server = await listen(None)
        server._router.are_all_proxies_quarantined.return_value = True
        assert await _refused_with(server) == Rep.GENERAL_FAILURE
        assert [(f.kind, f.status) for f in publish.failures] == [
            (FailureKind.ALL_PROXIES_QUARANTINED, 429)
        ]

    async def test_a_traffic_limit(self, listen: Any, publish: _Published) -> None:
        server = await listen(None)
        server._router.traffic_limit_status.return_value = 509
        assert await _refused_with(server) == Rep.NOT_ALLOWED
        assert [(f.kind, f.status) for f in publish.failures] == [
            (FailureKind.TRAFFIC_LIMIT_EXCEEDED, 509)
        ]

    async def test_every_exit_avoided(self, listen: Any, publish: _Published) -> None:
        server = await listen(None)
        server._router.avoided_site.return_value = AvoidedSite("www.google.com")
        assert await _refused_with(server, "www.google.com") == Rep.NOT_ALLOWED
        assert [(f.kind, f.target) for f in publish.failures] == [
            (FailureKind.EXITS_AVOIDED, "www.google.com:443")
        ]

    async def test_a_state_without_a_country(self, listen: Any, publish: _Published) -> None:
        server = await listen(None)
        assert await _refused_with(server, username="proj-st-ny") == Rep.NOT_ALLOWED
        assert [(f.kind, f.status) for f in publish.failures] == [
            (FailureKind.INVALID_LOCATION, 400)
        ]
        server._router.select_proxy_for_project.assert_not_called()

    async def test_a_location_mismatch(self, listen: Any, publish: _Published) -> None:
        row = _vendor_row(_closed_port())
        server = await listen(
            row, exit_verifier=_verifier(ExitDecision(row, rejection="Exit is in DE, not US"))
        )
        assert await _refused_with(server) == Rep.NOT_ALLOWED
        (failure,) = publish.failures
        assert (failure.kind, failure.message) == (
            FailureKind.PREFLIGHT_MISMATCH,
            "Exit is in DE, not US",
        )
        assert [c["success"] for c in publish.completed] == [False]

    async def test_a_vendor_that_never_answers(self, listen: Any, publish: _Published) -> None:
        async with _serving(_HttpVendor(answer=None)) as vendor:
            server = await listen(_vendor_row(vendor.port), timeout=0.3)
            assert await _refused_with(server) == Rep.TTL_EXPIRED
        assert [(f.kind, f.status, f.step) for f in publish.failures] == [
            (FailureKind.UPSTREAM_TIMEOUT, 504, "handshake")
        ]

    async def test_a_vendor_out_of_reach(self, listen: Any, publish: _Published) -> None:
        server = await listen(_vendor_row(_closed_port()))
        assert await _refused_with(server) == Rep.NETWORK_UNREACHABLE
        assert [f.kind for f in publish.failures] == [FailureKind.UPSTREAM_UNREACHABLE]

    @pytest.mark.parametrize(
        ("answer", "rep"),
        [
            (b"HTTP/1.1 403 Forbidden\r\n\r\n", Rep.NOT_ALLOWED),
            (b"HTTP/1.1 502 Bad Gateway\r\n\r\n", Rep.HOST_UNREACHABLE),
        ],
        ids=["4xx", "5xx"],
    )
    async def test_an_http_vendors_refusal(
        self, listen: Any, publish: _Published, answer: bytes, rep: Rep
    ) -> None:
        async with _serving(_HttpVendor(answer=answer)) as vendor:
            server = await listen(_vendor_row(vendor.port))
            assert await _refused_with(server) == rep
        (failure,) = publish.failures
        assert (failure.kind, failure.status, failure.upstream_status) == (
            FailureKind.UPSTREAM_REJECTED,
            502,
            int(answer.split()[1]),
        )

    async def test_a_socks5_vendors_refusal_passes_its_code_through(
        self, listen: Any, publish: _Published
    ) -> None:
        async with _serving(_SocksVendor(rep=Rep.CONNECTION_REFUSED)) as vendor:
            server = await listen(_vendor_row(vendor.port, ProxyProtocol.SOCKS5))
            assert await _refused_with(server) == Rep.CONNECTION_REFUSED
        (failure,) = publish.failures
        assert (failure.kind, failure.upstream_status, failure.upstream_reply) == (
            FailureKind.UPSTREAM_REJECTED,
            None,
            Rep.CONNECTION_REFUSED,
        )

    async def test_a_socks5_vendor_refusing_our_credentials(
        self, listen: Any, publish: _Published
    ) -> None:
        async with _serving(_SocksVendor(accept_credentials=False)) as vendor:
            server = await listen(_vendor_row(vendor.port, ProxyProtocol.SOCKS5))
            assert await _refused_with(server) == Rep.NOT_ALLOWED
        assert [(f.kind, f.upstream_reply) for f in publish.failures] == [
            (FailureKind.UPSTREAM_REJECTED, None)
        ]

    @pytest.mark.parametrize("cmd", [Command.BIND, 0x09], ids=["bind", "undefined"])
    async def test_an_unsupported_command_is_not_logged(
        self, listen: Any, publish: _Published, cmd: int
    ) -> None:
        server = await listen(_vendor_row(_closed_port()))
        assert await _refused_with(server, cmd=cmd) == Rep.COMMAND_NOT_SUPPORTED
        assert publish.failures == [] and publish.rejected == [] and publish.completed == []

    async def test_an_unknown_address_type_is_not_logged(
        self, listen: Any, publish: _Published
    ) -> None:
        server = await listen(_vendor_row(_closed_port()))
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(
            socks5.greeting()
            + socks5.credentials(USERNAME, "secret")
            + b"\x05\x01\x00\x02\x00\x00\x01\xbb"
        )
        assert await asyncio.wait_for(reader.read(), 5) == b"\x05\x02\x01\x00" + socks5.reply(
            Rep.ADDRESS_TYPE_NOT_SUPPORTED
        )
        await _closed(writer)
        assert publish.failures == [] and publish.rejected == []


class _Certificates(TLSCertManager):
    """A real CA that notes each host a certificate is made for."""

    def __init__(self, ca_dir: Path) -> None:
        super().__init__(ca_dir / "ca.crt", ca_dir / "ca.key")
        self._generate_ca()
        self.made: list[str] = []

    def get_server_ssl_context(self, hostname: str) -> ssl.SSLContext:
        self.made.append(hostname)
        return super().get_server_ssl_context(hostname)


class _AnsweringRelay:
    """The intercepted relay to the target: answers every request with ``hello``."""

    def __init__(self) -> None:
        self.last_upstream_headers: list[tuple[str, str]] = []

    async def send_request(
        self,
        method: str,
        url: str,
        headers: list[tuple[str, str]],
        body: bytes | None,
        proxy_url: str,
    ) -> tuple[int, str, list[tuple[str, str]], bytes]:
        return 200, "OK", [("Content-Type", "text/plain")], b"hello"

    async def close(self) -> None:
        pass


class TestInterception:
    """On an intercepting project the client's TLS starts after the success reply and ends at the gateway."""

    @staticmethod
    async def _intercepted_get(
        listen: Any, tmp_path: Path, host: str, server_name: str | None
    ) -> tuple[bytes, _Certificates, list[str], list[str]]:
        """A SOCKS5 CONNECT to ``host``, TLS naming ``server_name`` (no SNI when None) and one GET through it.

        The response, the CA, the hosts the relay was made for and the targets the vendor was asked for.
        """
        certificates = _Certificates(tmp_path)
        relayed_for: list[str] = []

        def create_relay(_project: Project, **kwargs: Any) -> _AnsweringRelay:
            relayed_for.append(kwargs["target_host"])
            return _AnsweringRelay()

        async with _serving(_HttpVendor()) as vendor:
            server = await listen(
                _vendor_row(vendor.port),
                project=INTERCEPTING,
                mitm_handler=MitmHandler(certificates),
            )
            with patch("api.core.mitm.create_relay", create_relay):
                reader, writer, reply = await _socks_connect(server, host)
                assert reply.rep == Rep.SUCCEEDED
                if server_name is None:
                    context = ssl.create_default_context()
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                else:
                    context = ssl.create_default_context(cafile=str(certificates.ca_cert_path))
                await asyncio.wait_for(writer.start_tls(context, server_hostname=server_name), 5)
                writer.write(
                    f"GET / HTTP/1.1\r\nHost: {server_name or host}\r\nConnection: close\r\n\r\n".encode()
                )
                response = await asyncio.wait_for(reader.read(), 5)
                await _closed(writer)
        return response, certificates, relayed_for, vendor.targets

    async def test_a_name_target_is_intercepted_after_the_reply(
        self, listen: Any, tmp_path: Path
    ) -> None:
        response, certificates, relayed_for, targets = await self._intercepted_get(
            listen, tmp_path, "intercepted.example.com", "intercepted.example.com"
        )
        assert response.startswith(b"HTTP/1.1 200") and response.endswith(b"hello")
        assert certificates.made == relayed_for == ["intercepted.example.com"]
        assert targets == ["intercepted.example.com:443"]

    async def test_an_address_target_is_intercepted_under_the_name_its_client_hello_asks_for(
        self, listen: Any, tmp_path: Path
    ) -> None:
        """A ``socks5://`` client resolved the name itself: the vendor is asked for the address, the MITM gets the SNI."""
        response, certificates, relayed_for, targets = await self._intercepted_get(
            listen, tmp_path, "203.0.113.7", "ip-target.example.com"
        )
        assert response.startswith(b"HTTP/1.1 200") and response.endswith(b"hello")
        assert certificates.made == relayed_for == ["ip-target.example.com"]
        assert targets == ["203.0.113.7:443"]

    async def test_an_address_target_without_a_name_is_intercepted_by_address(
        self, listen: Any, tmp_path: Path
    ) -> None:
        response, certificates, relayed_for, targets = await self._intercepted_get(
            listen, tmp_path, "203.0.113.7", None
        )
        assert response.startswith(b"HTTP/1.1 200") and response.endswith(b"hello")
        assert certificates.made == relayed_for == ["203.0.113.7"]
        assert targets == ["203.0.113.7:443"]


# Where the client's datagrams say they go: carried in their header, never contacted.
GOOGLE = ("142.250.70.78", 443)


class _Metering(RecordingMetering):
    """Recording metering whose meters count in flight on the test's ``inflight``."""

    def __init__(self, inflight: InFlight) -> None:
        super().__init__()
        self._inflight = inflight


class _Datagrams(asyncio.DatagramProtocol):
    """A loopback UDP socket that keeps what it receives: a client, or the vendor's relay answering each datagram with
    ``answer`` under the same header."""

    def __init__(self, answer: bytes | None = None) -> None:
        self.answer = answer
        self.received: asyncio.Queue[tuple[bytes, tuple[str, int]]] = asyncio.Queue()
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if data.startswith(RESOLVER_HEADER):
            # The relay looking a site name up: no such name, so the name's datagrams go on by name.
            if self.transport is not None:
                self.transport.sendto(
                    RESOLVER_HEADER + dns_answer(data[len(RESOLVER_HEADER) :], None), addr
                )
            return
        self.received.put_nowait((data, addr))
        length = socks5.header_length(data)
        if self.answer is not None and self.transport is not None and length is not None:
            self.transport.sendto(data[:length] + self.answer, addr)

    @property
    def port(self) -> int:
        assert self.transport is not None
        port: int = self.transport.get_extra_info("sockname")[1]
        return port

    async def next(self) -> tuple[bytes, tuple[str, int]]:
        return await asyncio.wait_for(self.received.get(), 5)


@dataclass
class _UdpVendor:
    """A vendor's SOCKS5 port taking UDP ASSOCIATE, through the codec: it binds the unspecified address, so its relay
    is its own address with ``relay_port``. It refuses with ``rep`` or the credentials, or never answers
    (``answers`` False); an association's control connection stays open until either side closes it."""

    rep: Rep = Rep.SUCCEEDED
    accept_credentials: bool = True
    answers: bool = True
    relay_port: int = 0
    seen: list[tuple[str, str, Socks5Request]] = field(default_factory=list)
    controls: list[asyncio.StreamWriter] = field(default_factory=list)
    ended: int = 0
    port: int = 0

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            assert await socks5.read_greeting(reader)
            writer.write(socks5.method_reply(Method.USERNAME_PASSWORD))
            username, password = await socks5.read_credentials(reader)
            writer.write(socks5.auth_reply(self.accept_credentials))
            await writer.drain()
            if not self.accept_credentials:
                return
            request = await Socks5Request.read(reader)
            self.seen.append((username, password, request))
            if self.answers:
                writer.write(socks5.reply(self.rep, "0.0.0.0", self.relay_port))
                await writer.drain()
                if self.rep is not Rep.SUCCEEDED:
                    return
            self.controls.append(writer)
            await reader.read()
        finally:
            writer.close()
            self.ended += 1


@dataclass
class _Association:
    """One ASSOCIATE through the listener: the client's control connection, the reply, and the client's UDP socket."""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    reply: Socks5Reply
    client: _Datagrams

    def send(self, payload: bytes, host: str = GOOGLE[0]) -> None:
        """A datagram for UDP 443 of ``host`` (Google's address unless named) to where the reply said."""
        assert self.client.transport is not None
        self.client.transport.sendto(
            socks5.udp_header(host, GOOGLE[1]) + payload, (self.reply.host, self.reply.port)
        )

    async def closed_by_the_gateway(self) -> bool:
        return await asyncio.wait_for(self.reader.read(), 5) == b""


@dataclass
class _UdpSetup:
    """A listener with a UDP relay, routing to a vendor that takes UDP ASSOCIATE, its relay answering ``pong``."""

    server: ProxyServer
    relay: UdpRelay
    meters: _Metering
    vendor: _UdpVendor
    vendor_relay: _Datagrams
    row: Proxy
    _transports: list[asyncio.BaseTransport]

    @property
    def router(self) -> MagicMock:
        router: MagicMock = self.server._router  # type: ignore[assignment]
        return router

    async def associate(self, username: str = USERNAME) -> _Association:
        reader, writer, reply = await _socks_connect(
            self.server, "0.0.0.0", 0, username=username, cmd=Command.UDP_ASSOCIATE
        )
        return _Association(reader, writer, reply, await self.client())

    async def client(self) -> _Datagrams:
        """Another UDP socket of the client, on a source port of its own."""
        transport, client = await asyncio.get_running_loop().create_datagram_endpoint(
            _Datagrams, local_addr=("127.0.0.1", 0)
        )
        self._transports.append(transport)
        return client

    async def refused_with(self, username: str = USERNAME) -> int:
        return await _refused_with(
            self.server, "0.0.0.0", port=0, username=username, cmd=Command.UDP_ASSOCIATE
        )

    async def relayed(self, association: _Association) -> None:
        """One datagram there and its answer back."""
        association.send(b"ping")
        await self.vendor_relay.next()
        await association.client.next()


@pytest.fixture
async def udp(
    listen: Any, inflight: InFlight
) -> AsyncIterator[Callable[..., Awaitable[_UdpSetup]]]:
    setups: list[_UdpSetup] = []
    servers: list[asyncio.Server] = []

    async def start(
        *,
        project: Project = PROJECT,
        relay: UdpRelay | None = None,
        vendor: _UdpVendor | None = None,
        routed: bool = True,
        check: Callable[[Proxy], ExitDecision] | None = None,
        exit_verifier: MagicMock | None = None,
    ) -> _UdpSetup:
        loop = asyncio.get_running_loop()
        vendor_transport, vendor_relay = await loop.create_datagram_endpoint(
            lambda: _Datagrams(answer=b"pong"), local_addr=("127.0.0.1", 0)
        )
        vendor = vendor or _UdpVendor()
        vendor.relay_port = vendor_relay.port
        vendor_server = await asyncio.start_server(vendor.serve, "127.0.0.1", 0)
        servers.append(vendor_server)
        vendor.port = vendor_server.sockets[0].getsockname()[1]
        row = _vendor_row(vendor.port)
        relay = relay or UdpRelay()
        meters = _Metering(inflight)
        if exit_verifier is None and check is not None:
            exit_verifier = _verifier(check(row))
        server = await listen(
            row if routed else None,
            project=project,
            udp_relay=relay,
            meters=meters,
            exit_verifier=exit_verifier,
        )
        server._router.udp_endpoint.return_value = UdpEndpoint(
            "127.0.0.1", vendor.port, "vendor-user-udp", "vendor-secret"
        )
        setup = _UdpSetup(server, relay, meters, vendor, vendor_relay, row, [vendor_transport])
        setups.append(setup)
        return setup

    yield start
    for setup in setups:
        await setup.server.stop()
        await setup.relay.stop()
        for transport in setup._transports:
            transport.close()
    for server in servers:
        server.close()


async def _completed(publish: _Published) -> dict[str, Any]:
    """The one completion published, once it is."""
    await asyncio.wait_for(_until(lambda: publish.completed), 5)
    (completed,) = publish.completed
    return completed


class TestAssociate:
    """A UDP ASSOCIATE: the reply naming where the client sends its datagrams, then one request until it ends."""

    async def test_the_reply_names_the_local_address_and_datagrams_go_both_ways(
        self, udp: Any, publish: _Published
    ) -> None:
        setup = await udp()
        association = await setup.associate()
        assert association.reply.rep == Rep.SUCCEEDED
        assert association.reply.host == "127.0.0.1" and association.reply.port not in (
            0,
            setup.server.port,
        )
        assert setup.relay.associations == 1

        association.send(b"ping")
        data, _ = await setup.vendor_relay.next()
        assert data == socks5.udp_header(*GOOGLE) + b"ping"
        data, source = await association.client.next()
        assert data == socks5.udp_header(*GOOGLE) + b"pong"
        assert source == (association.reply.host, association.reply.port)

        ((username, password, request),) = setup.vendor.seen
        assert (username, password, request.cmd) == (
            "vendor-user-udp",
            "vendor-secret",
            Command.UDP_ASSOCIATE,
        )
        select = setup.router.select_proxy_for_project.await_args
        assert select.args[:3] == (PROJECT.id, "s1", None) and select.kwargs["udp"] is True
        await _closed(association.writer)

        completed = await _completed(publish)
        # The association is the one request, on no host row: its QUIC connections count there themselves.
        assert (completed["success"], completed["demand"], completed["target_host"]) == (
            True,
            False,
            None,
        )
        assert completed["location"].key == "US"
        assert set(completed["steps"]) == {Step.ROUTE, Step.CONNECT, Step.HANDSHAKE}
        assert setup.meters.meters == [MeterRequest(setup.row, PROJECT.id, None, None)]
        # Payload bytes, past the SOCKS5 header, reported through its one meter under the "(http/3)" row, as "ping"
        # names no site; so the completion carries none again.
        assert [
            (report.sent, report.received, report.target_host) for report in setup.meters.reports
        ] == [(4, 4, HOST_HTTP3)]
        assert (completed["bytes_sent"], completed["bytes_received"]) == (0, 0)
        # Its one QUIC connection, answered, on the same row.
        (connection,) = setup.meters.host_requests
        assert (
            connection.proxy_id,
            connection.project_id,
            connection.host,
            connection.success,
        ) == (setup.row.id, PROJECT.id, HOST_HTTP3, True)
        assert connection.latency_ms >= 0 and connection.location == completed["location"]
        assert publish.failures == [] and publish.rejected == []
        assert (setup.relay.setups, setup.relay.associations) == (1, 0)
        await asyncio.wait_for(_until(lambda: setup.vendor.ended), 5)

    async def test_each_client_source_port_has_a_vendor_association_in_the_one_vendor_session(
        self, udp: Any, publish: _Published
    ) -> None:
        setup = await udp()
        association = await setup.associate()
        await setup.relayed(association)

        second = replace(association, client=await setup.client())
        second.send(b"ping")
        await setup.vendor_relay.next()
        await second.client.next()

        # The endpoint was rendered once, and the second port's vendor association opened to it with the same
        # credentials, so in the same vendor session; nothing was routed again.
        assert [(username, password, request.cmd) for username, password, request in setup.vendor.seen] == [
            ("vendor-user-udp", "vendor-secret", Command.UDP_ASSOCIATE)
        ] * 2
        setup.router.udp_endpoint.assert_called_once()
        assert setup.router.select_proxy_for_project.await_count == 1
        await _closed(association.writer)
        # Still one request, with a QUIC connection per port on the host rows; both vendor associations closed with it.
        assert (await _completed(publish))["success"] is True
        assert [connection.success for connection in setup.meters.host_requests] == [True, True]
        await asyncio.wait_for(_until(lambda: setup.vendor.ended == 2), 5)

    async def test_the_advertise_host_is_named_instead(self, udp: Any) -> None:
        setup = await udp(relay=UdpRelay("203.0.113.10"))
        association = await setup.associate()
        assert association.reply.rep == Rep.SUCCEEDED and association.reply.host == "203.0.113.10"
        await _closed(association.writer)

    async def test_no_relay_port_free_is_refused_before_routing(
        self, udp: Any, publish: _Published
    ) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as holder:
            holder.bind(("127.0.0.1", 0))
            port = holder.getsockname()[1]
            setup = await udp(relay=UdpRelay(port_range=(port, port)))
            assert await setup.refused_with() == Rep.GENERAL_FAILURE
        setup.router.select_proxy_for_project.assert_not_called()
        assert setup.relay.refused == Counter({AssociateRefusal.NO_PORT: 1})
        assert publish.failures == [] and publish.rejected == [] and publish.completed == []

    async def test_a_relay_at_its_socket_cap_refuses_before_routing(
        self, udp: Any, publish: _Published
    ) -> None:
        """The first association holds two sockets, its own and its vendor association's control connection, leaving
        three, too few for the four another may need for its first QUIC connection: the next is refused unrouted."""
        setup = await udp(relay=UdpRelay(max_sockets=5))
        held = await setup.associate()
        assert held.reply.rep == Rep.SUCCEEDED and setup.relay.sockets == 2

        assert await setup.refused_with(username="proj-sessid-s2-cc-us") == Rep.GENERAL_FAILURE

        setup.router.select_proxy_for_project.assert_called_once()
        assert setup.relay.refused == Counter({AssociateRefusal.AT_CAPACITY: 1})
        assert publish.failures == [] and publish.rejected == []
        await _closed(held.writer)
        await _until(lambda: setup.relay.sockets == 0)

    @pytest.mark.parametrize(
        "username", [USERNAME, "proj-st-ny"], ids=["routable", "invalid_location"]
    )
    async def test_a_listener_without_a_relay_does_not_take_udp(
        self, listen: Any, publish: _Published, username: str
    ) -> None:
        """The relay is off: answered as not supported before anything else, counted, and never logged."""
        server = await listen(_vendor_row(_closed_port()))
        assert (
            await _refused_with(
                server, "0.0.0.0", port=0, username=username, cmd=Command.UDP_ASSOCIATE
            )
            == Rep.COMMAND_NOT_SUPPORTED
        )
        assert server._udp_relay.refused == Counter({AssociateRefusal.RELAY_OFF: 1})
        assert publish.failures == [] and publish.rejected == [] and publish.completed == []
        server._router.select_proxy_for_project.assert_not_called()

    async def test_a_live_association_holds_its_session_at_each_sweep(self, udp: Any) -> None:
        setup = await udp()
        association = await setup.associate()
        await setup.relayed(association)
        setup.relay.sweep()
        setup.router.hold_session.assert_called_once_with(PROJECT.id, "s1", setup.row.id)
        await _closed(association.writer)

    async def test_an_association_without_a_session_holds_nothing(self, udp: Any) -> None:
        setup = await udp()
        association = await setup.associate(username="proj-cc-us")
        setup.relay.sweep()
        setup.router.hold_session.assert_not_called()
        await _closed(association.writer)

    async def test_a_pinned_association_leaves_its_sessions_binding_alone(self, udp: Any) -> None:
        """As a pinned request neither reads nor moves it: the session's unpinned TCP keeps its own exit."""
        setup = await udp()
        association = await setup.associate(username="proj-sessid-s1-prxy-p1")
        await setup.relayed(association)
        setup.relay.sweep()
        setup.router.hold_session.assert_not_called()
        await _closed(association.writer)

    async def test_a_refused_associates_port_is_free_for_the_next_one_at_once(
        self, udp: Any
    ) -> None:
        """Only a port a reply named rests once closed: refusals never use up a configured range."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as holder:
            holder.bind(("127.0.0.1", 0))
            port = holder.getsockname()[1]
        setup = await udp(relay=UdpRelay(port_range=(port, port)), routed=False)
        assert await setup.refused_with() == Rep.NOT_ALLOWED
        await _until(lambda: setup.relay.associations == 0)
        setup.router.select_proxy_for_project.return_value = setup.row

        association = await setup.associate()

        assert (association.reply.rep, association.reply.port) == (Rep.SUCCEEDED, port)
        await _closed(association.writer)


class TestAssociationSites:
    """Each QUIC connection of an association counts on the host row of its site, and the connector's domain blacklist
    in force applies to it by that name."""

    async def test_a_connection_named_in_its_header_counts_on_its_sites_host_row(
        self, udp: Any, publish: _Published
    ) -> None:
        setup = await udp()
        association = await setup.associate()

        association.send(b"ping", "WWW.Google.com")
        await setup.vendor_relay.next()
        await association.client.next()
        await _closed(association.writer)

        await _completed(publish)
        assert [
            (report.sent, report.received, report.target_host) for report in setup.meters.reports
        ] == [(4, 4, "www.google.com")]
        (connection,) = setup.meters.host_requests
        assert (connection.host, connection.success) == ("www.google.com", True)

    async def test_the_blacklist_in_force_drops_a_listed_site_and_an_edit_applies_to_the_live_association(
        self, udp: Any
    ) -> None:
        setup = await udp()
        setup.router.udp_domain_filter.return_value = RoutingConfig(domain_blacklist=["google.com"])
        association = await setup.associate()

        association.send(b"blocked", "www.google.com")
        await _until(lambda: setup.relay.dropped[DropReason.DOMAIN] == 1)
        association.send(b"blocked again", "www.google.com")
        await _until(lambda: setup.relay.dropped[DropReason.DOMAIN] == 2)
        # One read of the filter for the snapshot in force, and one verdict for the name.
        setup.router.udp_domain_filter.assert_called_once_with(setup.row.connector_id)
        # The blacklist is cleared: the next feed brings a new snapshot, and the next datagram goes through.
        setup.router.udp_domain_filter.return_value = None
        setup.router.snapshot = MagicMock()
        association.send(b"allowed", "www.google.com")

        data, _ = await setup.vendor_relay.next()
        assert data == socks5.udp_header("www.google.com", 443) + b"allowed"
        assert setup.relay.dropped[DropReason.DOMAIN] == 2
        await _closed(association.writer)


class TestAssociateRefusals:
    """Each refusal's reply code, and whether the failure log and demand see it."""

    @pytest.mark.parametrize("reason", ["intercepting", "no_udp_connector", "held_without_udp"])
    async def test_refusals_by_design_are_counted_by_the_relay_alone(
        self, udp: Any, publish: _Published, reason: str
    ) -> None:
        """No failure-log entry and no rejection, so Needs attention and demand never count them (Open decision 22)."""
        setup = await udp(
            project=INTERCEPTING if reason == "intercepting" else PROJECT, routed=False
        )
        setup.router.has_udp_connector.return_value = reason != "no_udp_connector"
        setup.router.held_without_udp.return_value = "Geonode"

        assert await setup.refused_with() == Rep.NOT_ALLOWED

        assert setup.relay.refused == Counter({AssociateRefusal(reason): 1})
        assert publish.failures == [] and publish.rejected == [] and publish.completed == []
        assert setup.relay.associations == 0
        if reason == "intercepting":
            setup.router.select_proxy_for_project.assert_not_called()

    async def test_a_pinned_row_without_udp_is_no_proxy_whatever_the_session_is_held_to(
        self, udp: Any, publish: _Published
    ) -> None:
        setup = await udp(routed=False)
        setup.router.held_without_udp.return_value = "Geonode"
        assert await setup.refused_with(username="proj-sessid-s1-prxy-p1") == Rep.NOT_ALLOWED
        (failure,) = publish.failures
        assert (failure.kind, failure.message) == (
            FailureKind.NO_PROXY_AVAILABLE,
            "Proxy p1 is not available for HTTP/3 (UDP)",
        )

    async def test_no_proxy_that_takes_udp_for_the_place(
        self, udp: Any, publish: _Published
    ) -> None:
        setup = await udp(routed=False)
        assert await setup.refused_with() == Rep.NOT_ALLOWED
        (failure,) = publish.failures
        assert (failure.kind, failure.status, failure.message) == (
            FailureKind.NO_PROXY_AVAILABLE,
            502,
            "No upstream proxy available for HTTP/3 (UDP) in US",
        )
        assert (failure.method, failure.target, failure.session_id, failure.location) == (
            "UDP ASSOCIATE",
            "udp",
            "s1",
            "US",
        )
        assert (publish.rejected, publish.demand) == (["no_proxy_available"], [False])
        router = setup.router
        for reason in (router.are_all_proxies_quarantined, router.avoided_site):
            assert reason.await_args.kwargs["udp"] is True
        assert router.traffic_limit_status.call_args.kwargs["udp"] is True
        # A reservation holds for UDP as for TCP, so the refusal names its connectors whatever their UDP.
        router.reserved_by.assert_called_once_with(PROJECT.id, None, LocationTarget(country="US"))
        router.has_udp_connector.assert_called_once_with(PROJECT.id, LocationTarget(country="US"))
        assert setup.relay.refused == Counter()

    @pytest.mark.parametrize(
        ("router_says", "rep", "kind", "status"),
        [
            (
                {"are_all_proxies_quarantined": True},
                Rep.GENERAL_FAILURE,
                FailureKind.ALL_PROXIES_QUARANTINED,
                429,
            ),
            (
                {"traffic_limit_status": 509},
                Rep.NOT_ALLOWED,
                FailureKind.TRAFFIC_LIMIT_EXCEEDED,
                509,
            ),
        ],
        ids=["quarantined", "traffic_limit"],
    )
    async def test_routing_refusals_are_logged_as_no_demand(
        self,
        udp: Any,
        publish: _Published,
        router_says: dict[str, Any],
        rep: Rep,
        kind: FailureKind,
        status: int,
    ) -> None:
        setup = await udp(routed=False)
        for name, value in router_says.items():
            getattr(setup.router, name).return_value = value
        assert await setup.refused_with() == rep
        assert [(f.kind, f.status, f.method) for f in publish.failures] == [
            (kind, status, "UDP ASSOCIATE")
        ]
        assert publish.demand == [False]

    async def test_a_state_without_a_country_binds_nothing(
        self, udp: Any, publish: _Published
    ) -> None:
        setup = await udp()
        assert await setup.refused_with(username="proj-st-ny") == Rep.NOT_ALLOWED
        assert [(f.kind, f.status, f.method) for f in publish.failures] == [
            (FailureKind.INVALID_LOCATION, 400, "UDP ASSOCIATE")
        ]
        assert publish.demand == [False]
        setup.router.select_proxy_for_project.assert_not_called()
        assert setup.relay.associations == 0

    async def test_a_location_mismatch_is_one_attempt_within_the_setup_budget(
        self, udp: Any, publish: _Published
    ) -> None:
        setup = await udp(check=lambda row: ExitDecision(row, rejection="Exit is in DE, not US"))
        assert await setup.refused_with() == Rep.NOT_ALLOWED
        (failure,) = publish.failures
        assert (failure.kind, failure.method) == (FailureKind.PREFLIGHT_MISMATCH, "UDP ASSOCIATE")
        completed = await _completed(publish)
        assert (completed["success"], completed["demand"]) == (False, False)
        verify = setup.server._exit_verifier.verify.call_args.kwargs
        assert verify["attempts"] == 1 and verify["target_host"] is None
        assert (
            0 < verify["echo_timeout"] <= ASSOCIATE_SETUP_SECONDS - VENDOR_ASSOCIATE_RESERVE_SECONDS
        )
        assert setup.vendor.seen == []
        assert setup.meters.meters == []

    async def test_a_check_that_passes_goes_on_to_the_vendor(
        self, udp: Any, publish: _Published
    ) -> None:
        setup = await udp(check=ExitDecision)
        association = await setup.associate()
        assert association.reply.rep == Rep.SUCCEEDED
        await _closed(association.writer)
        assert Step.PREFLIGHT in (await _completed(publish))["steps"]

    @pytest.mark.parametrize(
        ("vendor", "rep", "reply"),
        [
            ({"rep": Rep.NOT_ALLOWED}, Rep.NOT_ALLOWED, Rep.NOT_ALLOWED),
            ({"rep": Rep.HOST_UNREACHABLE}, Rep.HOST_UNREACHABLE, Rep.HOST_UNREACHABLE),
            ({"accept_credentials": False}, Rep.NOT_ALLOWED, None),
        ],
        ids=["not_allowed", "host_unreachable", "credentials"],
    )
    async def test_a_vendor_refusal(
        self, udp: Any, publish: _Published, vendor: dict[str, Any], rep: Rep, reply: Rep | None
    ) -> None:
        setup = await udp(vendor=_UdpVendor(**vendor))
        assert await setup.refused_with() == rep
        (failure,) = publish.failures
        assert (
            failure.kind,
            failure.status,
            failure.upstream_reply,
            failure.method,
            failure.step,
        ) == (FailureKind.UPSTREAM_REJECTED, 502, reply, "UDP ASSOCIATE", "handshake")
        completed = await _completed(publish)
        assert (completed["success"], completed["demand"], completed["bytes_sent"]) == (
            False,
            False,
            0,
        )

    async def test_a_vendor_out_of_reach(self, udp: Any, publish: _Published) -> None:
        setup = await udp()
        setup.router.udp_endpoint.return_value = UdpEndpoint("127.0.0.1", _closed_port(), "u", "p")
        assert await setup.refused_with() == Rep.NETWORK_UNREACHABLE
        assert [(f.kind, f.step) for f in publish.failures] == [
            (FailureKind.UPSTREAM_UNREACHABLE, "connect")
        ]
        assert [c["success"] for c in publish.completed] == [False]

    async def test_a_setup_past_its_deadline(
        self, udp: Any, publish: _Published, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(proxy_server, "ASSOCIATE_SETUP_SECONDS", 0.3)
        setup = await udp(vendor=_UdpVendor(answers=False))
        started = time.monotonic()
        assert await setup.refused_with() == Rep.TTL_EXPIRED
        assert time.monotonic() - started < 2
        (failure,) = publish.failures
        assert (failure.kind, failure.status, failure.step, failure.error_type) == (
            FailureKind.UPSTREAM_TIMEOUT,
            504,
            "handshake",
            "TimeoutError",
        )
        assert [c["success"] for c in publish.completed] == [False]

    async def test_a_vendor_username_too_long_for_socks5(
        self, udp: Any, publish: _Published
    ) -> None:
        setup = await udp()
        setup.router.udp_endpoint.side_effect = ValueError(
            "The vendor username for UDP is longer than 255 bytes"
        )
        assert await setup.refused_with() == Rep.GENERAL_FAILURE
        assert [(f.kind, f.message) for f in publish.failures] == [
            (FailureKind.UPSTREAM_ERROR, "The vendor username for UDP is longer than 255 bytes")
        ]
        assert setup.vendor.seen == []


# Where the echo speaks HTTP/3, as its Alt-Svc advertised.
ECHO_H3 = ("echo.example", 8443)


def _relay_verifier(
    decide: Callable[[Proxy], ExitDecision] = lambda proxy: ExitDecision(proxy, relay_echoed=True),
    *,
    applies: bool = True,
    follow: Callable[[Proxy], Proxy] = lambda proxy: proxy,
) -> MagicMock:
    """An exit verifier whose echo advertises HTTP/3 at ``ECHO_H3``: an association's check through its vendor's relay
    decides as ``decide`` says for the proxy it is given, by default after an echo through it, and its session is
    followed to the proxy ``follow`` gives."""
    verifier = MagicMock()
    verifier.applies.return_value = applies
    verifier.h3_authority.return_value = ECHO_H3
    verifier.follow_session = AsyncMock(side_effect=lambda _project, proxy, **_: follow(proxy))
    verifier.verify_relay = AsyncMock(
        side_effect=lambda _project, proxy, *_args, **_: decide(proxy)
    )
    verifier.verify = AsyncMock(side_effect=ExitDecision)
    return verifier


async def _never(*_args: Any, **_kwargs: Any) -> ExitDecision:
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


class TestAssociateCheckedOverHttp3:
    """While the echo advertises HTTP/3, an association's check is one HTTP/3 echo through its own vendor association,
    once that is up; any failure of it, or a verdict the rules refuse, refuses the association (control step 7)."""

    async def test_the_echo_runs_through_the_vendor_association_and_the_client_gets_another_in_its_session(
        self, udp: Any, publish: _Published
    ) -> None:
        verifier = _relay_verifier()
        setup = await udp(exit_verifier=verifier)

        association = await setup.associate()

        assert association.reply.rep == Rep.SUCCEEDED
        project, proxy, vendor, authority = verifier.verify_relay.await_args.args
        assert (project, proxy, authority) == (PROJECT, setup.row, ECHO_H3)
        # The vendor association was up when the echo went through its relay.
        assert vendor.relay == ("127.0.0.1", setup.vendor_relay.port)
        check = verifier.verify_relay.await_args.kwargs
        assert (check["session_id"], check["location"].key) == ("s1", "US")
        assert 0 < check["timeout"] <= RELAY_ECHO_SECONDS
        # No TCP echo before the vendor association.
        verifier.verify.assert_not_called()
        assert len(setup.vendor.seen) == 1
        await setup.relayed(association)
        # The client's first datagram opened a vendor association of its own, in the same vendor session: the one the
        # echo went through carries no client datagram.
        assert [(username, password) for username, password, _ in setup.vendor.seen] == [
            ("vendor-user-udp", "vendor-secret")
        ] * 2
        setup.router.udp_endpoint.assert_called_once()
        await _closed(association.writer)
        completed = await _completed(publish)
        assert (completed["success"], completed["demand"]) == (True, False)
        assert set(completed["steps"]) == {Step.ROUTE, Step.CONNECT, Step.HANDSHAKE, Step.PREFLIGHT}
        assert publish.failures == []
        assert setup.relay.setups == 1

    async def test_a_check_answered_without_an_echo_leaves_the_client_the_vendor_association_it_checked(
        self, udp: Any
    ) -> None:
        """A cached verdict, or a check not due, sends nothing through the vendor's relay: the client's first source
        port goes on the vendor association the check was asked on, as after a TCP check."""
        verifier = _relay_verifier(ExitDecision)
        setup = await udp(exit_verifier=verifier)

        association = await setup.associate()
        await setup.relayed(association)

        assert association.reply.rep == Rep.SUCCEEDED
        verifier.verify_relay.assert_awaited_once()
        assert len(setup.vendor.seen) == 1
        await _closed(association.writer)

    async def test_the_vendor_association_opens_in_the_vendor_session_the_tcp_verdict_is_on(
        self, udp: Any
    ) -> None:
        verifier = _relay_verifier(
            follow=lambda proxy: proxy.model_copy(update={"username": "vendor-user-moved"})
        )
        setup = await udp(exit_verifier=verifier)

        association = await setup.associate()

        assert association.reply.rep == Rep.SUCCEEDED
        follow = verifier.follow_session.await_args
        assert follow.args == (PROJECT, setup.row) and follow.kwargs["session_id"] == "s1"
        (endpoint_of,) = setup.router.udp_endpoint.call_args.args
        assert endpoint_of.username == "vendor-user-moved"
        assert verifier.verify_relay.await_args.args[1] is endpoint_of
        assert [meter.proxy for meter in setup.meters.meters] == [endpoint_of]
        await _closed(association.writer)

    @pytest.mark.parametrize(
        ("decision", "rep", "kind", "status"),
        [
            (
                {
                    "upstream_error": TimeoutError(
                        "No answer from the HTTP/3 echo through the vendor's UDP relay"
                    )
                },
                Rep.TTL_EXPIRED,
                FailureKind.UPSTREAM_TIMEOUT,
                504,
            ),
            (
                {
                    "upstream_error": RelayEchoFailedError(
                        "The HTTP/3 echo through the vendor's UDP relay gave no exit IP"
                    )
                },
                Rep.GENERAL_FAILURE,
                FailureKind.UPSTREAM_ERROR,
                502,
            ),
            (
                {"rejection": "Exit country mismatch: requested US, observed DE (198.51.100.7)"},
                Rep.NOT_ALLOWED,
                FailureKind.PREFLIGHT_MISMATCH,
                502,
            ),
        ],
        ids=["no_answer", "no_exit_ip", "mismatch"],
    )
    async def test_a_failed_or_refusing_echo_refuses_the_association(
        self,
        udp: Any,
        publish: _Published,
        decision: dict[str, Any],
        rep: Rep,
        kind: FailureKind,
        status: int,
    ) -> None:
        verifier = _relay_verifier(lambda proxy: ExitDecision(proxy, **decision))
        setup = await udp(exit_verifier=verifier)

        assert await setup.refused_with() == rep

        (failure,) = publish.failures
        assert (failure.kind, failure.status, failure.method, failure.step, failure.proxy_id) == (
            kind,
            status,
            "UDP ASSOCIATE",
            "preflight",
            setup.row.id,
        )
        assert failure.message == str(decision.get("upstream_error") or decision["rejection"])
        # One failed request, through the meter the vendor association began, and no rejection.
        completed = await _completed(publish)
        assert (completed["success"], completed["demand"], completed["bytes_sent"]) == (
            False,
            False,
            0,
        )
        assert publish.rejected == []
        # The vendor association it was checked through is closed, and nothing was set up.
        await asyncio.wait_for(_until(lambda: setup.vendor.ended), 5)
        assert (setup.relay.setups, setup.relay.associations) == (0, 0)

    async def test_an_echo_past_the_setup_deadline_is_a_timeout_in_its_step(
        self, udp: Any, publish: _Published, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(proxy_server, "ASSOCIATE_SETUP_SECONDS", 0.3)
        verifier = _relay_verifier()
        verifier.verify_relay.side_effect = _never
        setup = await udp(exit_verifier=verifier)

        assert await setup.refused_with() == Rep.TTL_EXPIRED

        # The echo was given no more than the setup had left.
        assert verifier.verify_relay.await_args.kwargs["timeout"] <= 0.3
        (failure,) = publish.failures
        assert (failure.kind, failure.status, failure.step, failure.error_type) == (
            FailureKind.UPSTREAM_TIMEOUT,
            504,
            "preflight",
            "TimeoutError",
        )
        assert failure.message.startswith("The UDP association was not set up within")
        assert [c["success"] for c in publish.completed] == [False]
        await asyncio.wait_for(_until(lambda: setup.vendor.ended), 5)

    async def test_where_no_check_applies_no_echo_runs_on_either_path(
        self, udp: Any, publish: _Published
    ) -> None:
        verifier = _relay_verifier(applies=False)
        setup = await udp(exit_verifier=verifier)

        association = await setup.associate()

        assert association.reply.rep == Rep.SUCCEEDED
        for check in (verifier.verify, verifier.verify_relay, verifier.follow_session):
            check.assert_not_called()
        await _closed(association.writer)
        assert Step.PREFLIGHT not in (await _completed(publish))["steps"]


class TestAssociationEnds:
    """What ends a running association; only its traffic limit is a failure, and it completes once."""

    async def test_a_traffic_limit_ends_it_at_the_next_sweep(
        self, udp: Any, publish: _Published
    ) -> None:
        setup = await udp()
        association = await setup.associate()
        await setup.relayed(association)
        setup.meters.interrupted = True

        setup.relay.sweep()

        assert await association.closed_by_the_gateway()
        completed = await _completed(publish)
        assert completed["success"] is False and setup.meters.reported() == (4, 4)
        (failure,) = publish.failures
        assert (failure.kind, failure.status, failure.method, failure.step) == (
            FailureKind.TRAFFIC_LIMIT_EXCEEDED,
            509,
            "UDP ASSOCIATE",
            None,
        )
        await asyncio.wait_for(_until(lambda: setup.vendor.ended), 5)

    async def test_a_connector_that_stops_taking_udp_ends_it_at_the_next_sweep(
        self, udp: Any, publish: _Published
    ) -> None:
        setup = await udp()
        association = await setup.associate()
        setup.router.takes_udp.return_value = False

        setup.relay.sweep()

        assert await association.closed_by_the_gateway()
        assert (await _completed(publish))["success"] is True
        assert publish.failures == []
        setup.router.takes_udp.assert_called_with(setup.row.connector_id)

    async def test_the_vendor_closing_its_control_connection_ends_it(
        self, udp: Any, publish: _Published
    ) -> None:
        setup = await udp()
        association = await setup.associate()
        (control,) = setup.vendor.controls
        control.close()

        assert await association.closed_by_the_gateway()
        assert (await _completed(publish))["success"] is True
        assert publish.failures == []

    async def test_the_gateway_stopping_ends_it(self, udp: Any, publish: _Published) -> None:
        setup = await udp()
        association = await setup.associate()
        await setup.relayed(association)

        await setup.server.stop()

        assert await association.closed_by_the_gateway()
        completed = await _completed(publish)
        assert completed["success"] is True and setup.meters.reported() == (4, 4)
        assert publish.failures == []
        assert setup.relay.associations == 0

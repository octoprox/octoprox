# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for the echo endpoint helpers, which address is the client's and the answer without databases, and for /echo over HTTP/3.

The HTTP/3 echo is asked by an in-process aioquic client that verifies the self-signed P-256 certificate each test
makes; the route and role tests use the helpers here too.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import structlog
from aioquic.asyncio.client import connect
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.h3.connection import H3_ALPN, H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import HandshakeCompleted, QuicEvent
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from starlette.datastructures import Headers

from api.core.client_address import client_ip, forwarded_for_of, parse_trusted
from api.core.config import Settings
from api.geo.echo import build_echo
from api.geo.echo_h3 import EchoH3Outcome, EchoH3Server
from api.geo.store import GeoDatabaseStore
from tests.geo.test_readers import MAXMIND_RECORD, write_mmdb
from tests.waits import until


class TestForwardedForOf:
    def test_every_line_in_order(self) -> None:
        """A balancer's own line after the client's forged one, as HAProxy adds it, reads as an appended list."""
        lines = Headers(raw=[(b"x-forwarded-for", b"203.0.113.66"), (b"x-forwarded-for", b"198.51.100.7")])
        assert forwarded_for_of(lines) == "203.0.113.66, 198.51.100.7"
        assert client_ip("10.1.2.3", forwarded_for_of(lines), parse_trusted(["10.0.0.0/8"])) == "198.51.100.7"
        assert forwarded_for_of(Headers()) is None


class TestClientIp:
    def test_peer_by_default(self) -> None:
        assert client_ip("203.0.113.7", "198.51.100.1", []) == "203.0.113.7"

    def test_forwarded_only_from_trusted_peer(self) -> None:
        trusted = parse_trusted(["10.0.0.0/8", "bad", ""])
        assert client_ip("10.1.2.3", "198.51.100.1, 10.1.2.3", trusted) == "198.51.100.1"
        assert client_ip("203.0.113.7", "198.51.100.1", trusted) == "203.0.113.7"
        assert client_ip("10.1.2.3", "garbage", trusted) == "10.1.2.3"

    def test_rightmost_untrusted_hop_is_the_exit(self) -> None:
        """A proxy that appends the requester's address must not be echoed back as the exit."""
        trusted = parse_trusted(["10.0.0.0/8"])
        # Octoprox (203.0.113.7) -> vendor proxy adds it -> exit 198.51.100.1 -> the load balancer appends the exit.
        assert client_ip("10.1.2.3", "203.0.113.7, 198.51.100.1", trusted) == "198.51.100.1"
        # Trusted hops to the right (a second balancer) are skipped; junk is skipped.
        assert client_ip("10.1.2.3", "198.51.100.1, 10.9.9.9", trusted) == "198.51.100.1"
        assert client_ip("10.1.2.3", "198.51.100.1, junk", trusted) == "198.51.100.1"
        # Nothing but trusted hops: fall back to the peer rather than inventing an exit.
        assert client_ip("10.1.2.3", "10.5.5.5", trusted) == "10.1.2.3"

    def test_invalid_peer(self) -> None:
        assert client_ip(None, None, []) is None
        assert client_ip("localhost", None, []) is None


class TestBuildEcho:
    def test_without_store(self) -> None:
        response = build_echo("203.0.113.7", None, nonce="abc")
        assert response.ip == "203.0.113.7" and response.country is None and response.nonce == "abc"
        assert response.databases == []


# --- /echo over HTTP/3 ---------------------------------------------------------------------


def write_certificate(directory: Path, name: str = "echo") -> tuple[Path, Path]:
    """A self-signed P-256 certificate for localhost and 127.0.0.1 and its key, written as PEM files in ``directory``."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / f"{name}.crt", directory / f"{name}.key"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return cert_path, key_path


def free_udp_port() -> int:
    """A UDP port no socket holds on 127.0.0.1 now."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def http3_settings(directory: Path) -> dict[str, Any]:
    """Settings that turn the HTTP/3 echo on at a free port, with a fresh certificate in ``directory`` (``echo.crt``)."""
    cert_path, key_path = write_certificate(directory)
    return {
        "geo_echo_http3_port": free_udp_port(),
        "geo_echo_http3_cert_path": str(cert_path),
        "geo_echo_http3_key_path": str(key_path),
    }


@dataclass
class H3Answer:
    """An HTTP/3 answer as the client read it, and the certificate the server presented."""

    status: int
    headers: dict[str, str]
    body: bytes
    certificate: x509.Certificate

    def json(self) -> Any:
        return json.loads(self.body)


class _H3Client(QuicConnectionProtocol):
    """A client connection that sends requests and reads each answer whole."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.http = H3Connection(self._quic)
        self.certificates: list[x509.Certificate] = []
        self._answers: dict[int, asyncio.Future[tuple[int, dict[str, str], bytes]]] = {}
        self._headers: dict[int, dict[str, str]] = {}
        self._bodies: dict[int, bytearray] = {}

    def quic_event_received(self, event: QuicEvent) -> None:
        if isinstance(event, HandshakeCompleted):
            self.certificates = event.peer_certificates
        for http_event in self.http.handle_event(event):
            if isinstance(http_event, HeadersReceived):
                self._headers[http_event.stream_id] = {k.decode(): v.decode() for k, v in http_event.headers}
            elif isinstance(http_event, DataReceived):
                self._bodies.setdefault(http_event.stream_id, bytearray()).extend(http_event.data)
            else:
                continue
            if http_event.stream_ended:
                headers = self._headers.pop(http_event.stream_id)
                body = bytes(self._bodies.pop(http_event.stream_id, b""))
                self._answers.pop(http_event.stream_id).set_result((int(headers.pop(":status")), headers, body))

    async def request(self, method: str, path: str) -> tuple[int, dict[str, str], bytes]:
        stream_id = self._quic.get_next_available_stream_id()
        answer: asyncio.Future[tuple[int, dict[str, str], bytes]] = asyncio.get_running_loop().create_future()
        self._answers[stream_id] = answer
        request = [(b":method", method), (b":scheme", "https"), (b":authority", "localhost"), (b":path", path)]
        self.http.send_headers(stream_id, [(name, str(value).encode()) for name, value in request], end_stream=True)
        self.transmit()
        return await answer


async def h3_request(port: int, path: str = "/echo", *, trusting: Path, method: str = "GET") -> H3Answer:
    """``method path`` over HTTP/3 to 127.0.0.1:``port``, the server verified as localhost against the ``trusting`` PEM."""
    configuration = QuicConfiguration(is_client=True, alpn_protocols=H3_ALPN, server_name="localhost")
    configuration.load_verify_locations(cadata=trusting.read_bytes())
    async with (
        asyncio.timeout(10),
        connect("127.0.0.1", port, configuration=configuration, create_protocol=_H3Client) as client,
    ):
        assert isinstance(client, _H3Client)
        status, headers, body = await client.request(method, path)
        return H3Answer(status, headers, body, client.certificates[0])


def serial_of(cert_path: Path) -> int:
    return x509.load_pem_x509_certificate(cert_path.read_bytes()).serial_number


def touch_later(path: Path) -> None:
    """Move ``path``'s modification time a second on, so a change shows whatever the file system's clock resolution."""
    stat = os.stat(path)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))


@pytest.fixture
async def start_echo_h3(tmp_path: Path) -> AsyncIterator[Callable[..., Awaitable[EchoH3Server]]]:
    """Starts an HTTP/3 echo on 127.0.0.1 with the settings given, its certificate in ``tmp_path / "echo.crt"``."""
    started: list[EchoH3Server] = []

    async def start(store: GeoDatabaseStore | None = None, **overrides: Any) -> EchoH3Server:
        settings = Settings(_env_file=None, host="127.0.0.1", **http3_settings(tmp_path), **overrides)  # type: ignore[call-arg]
        server = EchoH3Server(settings, store)
        started.append(server)
        await server.start()
        return server

    yield start
    for server in started:
        await server.stop()


class TestEchoOverHttp3:
    async def test_answers_the_peer_and_nonce_from_the_databases_as_the_tcp_echo_does(
        self, start_echo_h3: Callable[..., Awaitable[EchoH3Server]], tmp_path: Path
    ) -> None:
        db = write_mmdb(tmp_path / "city.mmdb", "GeoLite2-City", {"127.0.0.0/8": MAXMIND_RECORD})
        store = GeoDatabaseStore(None, str(tmp_path / "cache"), [{"path": str(db)}])
        await store.sync_all()
        server = await start_echo_h3(store)

        answer = await h3_request(server.port, "/echo?nonce=n0&nonce=n1", trusting=tmp_path / "echo.crt")

        assert answer.status == 200
        assert answer.headers["content-type"] == "application/json"
        assert answer.headers["alt-svc"] == f'h3=":{server.port}"; ma=3600'
        body = answer.json()
        assert (body["ip"], body["country"], body["city"], body["nonce"]) == ("127.0.0.1", "GB", "London", "n1")
        assert body["databases"]
        assert server.outcomes == {EchoH3Outcome.SERVED: 1}
        store.close_all()

    async def test_without_a_database_the_answer_is_the_ip_and_the_advertised_authority_is_the_setting(
        self, start_echo_h3: Callable[..., Awaitable[EchoH3Server]], tmp_path: Path
    ) -> None:
        server = await start_echo_h3(geo_echo_http3_advertise="echo.example.com:8443", geo_echo_http3_max_age=300)

        answer = await h3_request(server.port, trusting=tmp_path / "echo.crt")

        assert answer.status == 200
        assert answer.headers["alt-svc"] == 'h3="echo.example.com:8443"; ma=300'
        body = answer.json()
        # As the TCP answer: what no database says is left out, not null.
        assert body["ip"] == "127.0.0.1" and "country" not in body and "nonce" not in body

    async def test_a_peer_inside_the_trusted_proxies_gets_a_400(
        self, start_echo_h3: Callable[..., Awaitable[EchoH3Server]], tmp_path: Path
    ) -> None:
        """QUIC carries no X-Forwarded-For: a balancer's own address would contradict every check made with it."""
        server = await start_echo_h3(geo_echo_trusted_proxies=["127.0.0.0/8"])

        answer = await h3_request(server.port, trusting=tmp_path / "echo.crt")

        assert answer.status == 400
        assert "trusted proxy" in answer.json()["detail"]
        assert server.outcomes == {EchoH3Outcome.TRUSTED_PEER: 1}

    @pytest.mark.parametrize(
        ("method", "path", "status"),
        [
            ("GET", "/", 404), ("GET", "/echo/more", 404), ("GET", "/ip", 404), ("POST", "/echo", 405),
            ("HEAD", "/echo", 405), ("GET", "//[", 400),
        ],
    )
    async def test_answers_nothing_else(
        self, start_echo_h3: Callable[..., Awaitable[EchoH3Server]], tmp_path: Path, method: str, path: str, status: int
    ) -> None:
        server = await start_echo_h3()

        answer = await h3_request(server.port, path, trusting=tmp_path / "echo.crt", method=method)

        assert answer.status == status
        assert answer.headers["alt-svc"] == f'h3=":{server.port}"; ma=3600'
        assert ("allow" in answer.headers) == (status == 405)
        assert server.outcomes == {}

    async def test_a_handshake_that_fails_is_counted(
        self, start_echo_h3: Callable[..., Awaitable[EchoH3Server]], tmp_path: Path
    ) -> None:
        server = await start_echo_h3()
        stranger, _ = write_certificate(tmp_path, "stranger")

        with pytest.raises(ConnectionError):
            await h3_request(server.port, trusting=stranger)

        await until(lambda: server.outcomes[EchoH3Outcome.HANDSHAKE_FAILED] == 1)
        assert server.outcomes[EchoH3Outcome.SERVED] == 0

    async def test_a_renewed_certificate_is_presented_without_a_restart(
        self, start_echo_h3: Callable[..., Awaitable[EchoH3Server]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("api.geo.echo_h3.CERTIFICATE_CHECK_SECONDS", 0.05)
        server = await start_echo_h3()
        cert_path = tmp_path / "echo.crt"
        first = serial_of(cert_path)
        assert (await h3_request(server.port, trusting=cert_path)).certificate.serial_number == first

        # Renewed in place, as a Secret's mount or certbot does.
        write_certificate(tmp_path)
        touch_later(cert_path)
        renewed = serial_of(cert_path)

        async def presents_the_renewed_one() -> bool:
            try:
                answer = await h3_request(server.port, trusting=cert_path)
            except ConnectionError:
                return False
            return answer.certificate.serial_number == renewed

        await until(presents_the_renewed_one)

    async def test_a_certificate_that_does_not_load_leaves_the_one_before(
        self, start_echo_h3: Callable[..., Awaitable[EchoH3Server]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("api.geo.echo_h3.CERTIFICATE_CHECK_SECONDS", 0.05)
        server = await start_echo_h3()
        cert_path = tmp_path / "echo.crt"
        good = cert_path.read_bytes()

        with structlog.testing.capture_logs() as logs:
            cert_path.write_text("not a certificate")
            touch_later(cert_path)
            await until(lambda: any(log["event"].startswith("HTTP/3 echo certificate not reloaded") for log in logs))

        (tmp_path / "trusted.crt").write_bytes(good)
        answer = await h3_request(server.port, trusting=tmp_path / "trusted.crt")
        assert answer.status == 200

    async def test_a_quiet_connection_is_dropped_after_the_idle_timeout(
        self, start_echo_h3: Callable[..., Awaitable[EchoH3Server]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An echo takes one round trip: connections that go quiet, a flood's handshakes among them, do not pile up."""
        monkeypatch.setattr("api.geo.echo_h3.IDLE_TIMEOUT_SECONDS", 0.3)
        server = await start_echo_h3()
        configuration = QuicConfiguration(is_client=True, alpn_protocols=H3_ALPN, server_name="localhost")
        configuration.load_verify_locations(cadata=(tmp_path / "echo.crt").read_bytes())

        async with connect("127.0.0.1", server.port, configuration=configuration, create_protocol=_H3Client) as client:
            assert isinstance(client, _H3Client)
            assert (await client.request("GET", "/echo"))[0] == 200
            assert server.connections == 1
            await until(lambda: server.connections == 0, timeout=3)

    async def test_past_its_most_connections_new_ones_are_turned_away_until_one_ends(
        self, start_echo_h3: Callable[..., Awaitable[EchoH3Server]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A flood of handshakes costs a header read each once the echo holds its most, never a handshake or its state."""
        monkeypatch.setattr("api.geo.echo_h3.MAX_CONNECTIONS", 1)
        server = await start_echo_h3()
        configuration = QuicConfiguration(is_client=True, alpn_protocols=H3_ALPN, server_name="localhost")
        configuration.load_verify_locations(cadata=(tmp_path / "echo.crt").read_bytes())

        async with connect("127.0.0.1", server.port, configuration=configuration, create_protocol=_H3Client) as first:
            assert isinstance(first, _H3Client)
            assert (await first.request("GET", "/echo"))[0] == 200
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.5):
                    await h3_request(server.port, trusting=tmp_path / "echo.crt")
            # The connection being served is not disturbed.
            assert (await first.request("GET", "/echo"))[0] == 200

        assert server.outcomes[EchoH3Outcome.BUSY] >= 1
        await until(lambda: server.connections == 0, timeout=3)
        assert (await h3_request(server.port, trusting=tmp_path / "echo.crt")).status == 200

    async def test_once_stopped_it_advertises_clear(
        self, start_echo_h3: Callable[..., Awaitable[EchoH3Server]], tmp_path: Path
    ) -> None:
        server = await start_echo_h3()
        assert server.running and server.alt_svc.startswith('h3="')

        await server.stop()
        await server.stop()

        assert not server.running and server.alt_svc == "clear"

        def port_is_free() -> bool:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as again:
                try:
                    again.bind(("127.0.0.1", server.port))
                except OSError:
                    return False
                return True

        # Its socket closes as the loop turns.
        await until(port_is_free, timeout=1)

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Octoprox's own UDP ASSOCIATE with a vendor: what it sends, which relay address it keeps, and how each failure classifies.

A loopback SOCKS5 server stands in for the vendor, speaking the server side of the same codec.
"""

import asyncio
import socket
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import pytest
from python_socks import ProxyConnectionError, ProxyError

from api.core import socks5
from api.core.failure_log import build_failure, classify_upstream_error, socks_reply
from api.core.proxy_server import (
    KEEPALIVE_IDLE_SECONDS,
    KEEPALIVE_INTERVAL_SECONDS,
    KEEPALIVE_PROBES,
    USER_TIMEOUT_MS,
)
from api.core.socks5 import Command, Method, Rep, Socks5Request, rep_for
from api.core.stats import FailureKind
from api.core.vendor_udp import SocksRefusedError, VendorAssociation, open_udp_association, plain_ip
from api.models.proxy import Proxy, ProxyProtocol

# The idle-time option: TCP_KEEPIDLE on Linux, TCP_KEEPALIVE on macOS.
TCP_KEEPIDLE: int = getattr(socket, "TCP_KEEPIDLE", getattr(socket, "TCP_KEEPALIVE", 0))
# Linux only; None where the platform has no user timeout.
TCP_USER_TIMEOUT: int | None = getattr(socket, "TCP_USER_TIMEOUT", None)
# The row an association renders from: Plainproxies' rows are HTTP rows, so a reply code must not read as a status.
ROW = Proxy(
    host="proxy.example", port=8080, protocol=ProxyProtocol.HTTP, connector_id="connector-1"
)
GLOBAL_BND = ("8.8.8.8", 40001)


@dataclass
class FakeVendor:
    """A SOCKS5 server on loopback answering UDP ASSOCIATE as told, and noting what it was sent."""

    method: int = Method.USERNAME_PASSWORD
    auth_status: int = socks5.AUTH_SUCCESS
    rep: int = Rep.SUCCEEDED
    bound: tuple[str, int] = GLOBAL_BND
    # Sent in place of the reply, as is, before closing.
    raw_reply: bytes | None = None
    credentials: tuple[str, str] | None = None
    request: Socks5Request | None = None
    # Set once the client closed the control connection.
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    port: int = 0

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await socks5.read_greeting(reader)
            writer.write(bytes((socks5.VERSION, self.method)))
            if self.method == Method.USERNAME_PASSWORD:
                self.credentials = await socks5.read_credentials(reader)
                writer.write(bytes((socks5.AUTH_VERSION, self.auth_status)))
                if self.auth_status == socks5.AUTH_SUCCESS:
                    self.request = await Socks5Request.read(reader)
                    if self.raw_reply is not None:
                        # A server that garbles its reply closes after it, or a cut one would be waited on.
                        writer.write(self.raw_reply)
                        await writer.drain()
                        return
                    writer.write(
                        bytes((socks5.VERSION, self.rep, 0)) + socks5.encode_address(*self.bound)
                    )
            await writer.drain()
            await reader.read()
        except (socks5.Socks5Error, ConnectionError):
            pass
        finally:
            self.closed.set()
            writer.close()


@pytest.fixture
async def vendor() -> AsyncIterator[FakeVendor]:
    fake = FakeVendor()
    server = await asyncio.start_server(fake.serve, "127.0.0.1", 0)
    fake.port = server.sockets[0].getsockname()[1]
    yield fake
    server.close()


async def _open(vendor: FakeVendor) -> VendorAssociation:
    return await asyncio.wait_for(
        open_udp_association("127.0.0.1", vendor.port, "user-sessid-1", "secret"), 5
    )


def _closed_port() -> int:
    """A loopback TCP port nothing listens on."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


def _reply_to_client(exc: BaseException) -> Rep:
    """The SOCKS5 reply the gateway's client gets for an association that failed with ``exc``."""
    kind, status = classify_upstream_error(exc, ROW)
    failure = build_failure(
        "project-1",
        kind,
        502,
        str(exc),
        proxy=ROW,
        exc=exc,
        upstream_status=status,
        upstream_reply=socks_reply(exc, ROW),
    )
    return rep_for(failure)


class TestAssociating:
    async def test_a_global_bound_address_is_the_relay(self, vendor: FakeVendor) -> None:
        connected: list[bool] = []

        association = await open_udp_association(
            "127.0.0.1",
            vendor.port,
            "user-sessid-1",
            "secret",
            on_connected=lambda: connected.append(True),
        )
        association.close()

        assert association.relay == GLOBAL_BND
        assert vendor.credentials == ("user-sessid-1", "secret")
        assert vendor.request == Socks5Request(Command.UDP_ASSOCIATE, "0.0.0.0", 0)
        assert connected == [True]

    @pytest.mark.parametrize(
        "bound",
        [
            "0.0.0.0",
            "::",
            "10.1.2.3",
            "172.16.0.9",
            "192.168.1.1",
            "127.0.0.5",
            "::1",
            "169.254.1.1",
            "fe80::1",
            "100.64.0.1",
            "224.0.0.1",
            "ff02::1",
            "::ffff:10.1.2.3",
            "localhost",
        ],
    )
    async def test_a_bound_address_that_is_not_global_unicast_is_replaced_by_the_servers_own(
        self, vendor: FakeVendor, bound: str
    ) -> None:
        vendor.bound = (bound, 40002)

        association = await _open(vendor)
        association.close()

        assert association.relay == ("127.0.0.1", 40002)

    async def test_the_control_connection_is_kept_alive(self, vendor: FakeVendor) -> None:
        association = await _open(vendor)
        sock = association.writer.get_extra_info("socket")
        try:
            assert (
                sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0,
                sock.getsockopt(socket.IPPROTO_TCP, TCP_KEEPIDLE),
                sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL),
                sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT),
                sock.getsockopt(socket.IPPROTO_TCP, TCP_USER_TIMEOUT)
                if TCP_USER_TIMEOUT is not None
                else None,
            ) == (
                True,
                KEEPALIVE_IDLE_SECONDS,
                KEEPALIVE_INTERVAL_SECONDS,
                KEEPALIVE_PROBES,
                USER_TIMEOUT_MS if TCP_USER_TIMEOUT is not None else None,
            )
        finally:
            association.close()

    async def test_closing_ends_the_control_connection(self, vendor: FakeVendor) -> None:
        association = await _open(vendor)

        association.close()
        association.close()

        await asyncio.wait_for(vendor.closed.wait(), 5)


class TestRefusals:
    @pytest.mark.parametrize("rep", [Rep.NOT_ALLOWED, Rep.GENERAL_FAILURE, Rep.TTL_EXPIRED, 0x2A])
    async def test_a_refused_request_passes_the_vendors_code_through(
        self, vendor: FakeVendor, rep: int
    ) -> None:
        vendor.rep = rep

        with pytest.raises(SocksRefusedError) as raised:
            await _open(vendor)

        assert raised.value.socks_reply == rep
        assert raised.value.upstream_status is None
        assert classify_upstream_error(raised.value, ROW) == (FailureKind.UPSTREAM_REJECTED, None)
        assert socks_reply(raised.value, ROW) == rep
        assert _reply_to_client(raised.value) == (rep if rep in tuple(Rep) else Rep.GENERAL_FAILURE)
        await asyncio.wait_for(vendor.closed.wait(), 5)

    async def test_refused_credentials_are_a_refusal_without_a_code(
        self, vendor: FakeVendor
    ) -> None:
        vendor.auth_status = 0x02

        with pytest.raises(SocksRefusedError, match="authentication failure.*0x02") as raised:
            await _open(vendor)

        assert raised.value.socks_reply is None
        assert classify_upstream_error(raised.value, ROW) == (FailureKind.UPSTREAM_REJECTED, None)
        assert _reply_to_client(raised.value) == Rep.NOT_ALLOWED
        assert vendor.request is None
        await asyncio.wait_for(vendor.closed.wait(), 5)

    async def test_refused_methods_are_a_refusal_without_a_code(self, vendor: FakeVendor) -> None:
        vendor.method = Method.NO_ACCEPTABLE

        with pytest.raises(
            SocksRefusedError, match="No acceptable authentication methods"
        ) as raised:
            await _open(vendor)

        assert raised.value.socks_reply is None
        assert _reply_to_client(raised.value) == Rep.NOT_ALLOWED

    async def test_an_unreachable_vendor(self) -> None:
        port = _closed_port()

        with pytest.raises(ProxyConnectionError, match=f"127.0.0.1:{port}") as raised:
            await open_udp_association("127.0.0.1", port, "user", "secret")

        assert classify_upstream_error(raised.value, ROW) == (
            FailureKind.UPSTREAM_UNREACHABLE,
            None,
        )
        assert _reply_to_client(raised.value) == Rep.NETWORK_UNREACHABLE

    @pytest.mark.parametrize(
        "reply",
        [
            b"\x04\x5a\x00\x00\x00\x00\x00\x00",
            b"\x05\x00\x00\x09\x00",
            b"\x05\x00\x00\x01\x08\x08",
            b"\x05\x00\x00\x01\x08\x08\x08\x08\x00\x00",
        ],
        ids=["socks4", "unknown address type", "cut", "no relay port"],
    )
    async def test_a_garbled_reply_is_an_upstream_error(
        self, vendor: FakeVendor, reply: bytes
    ) -> None:
        vendor.raw_reply = reply

        with pytest.raises(ProxyError) as raised:
            await _open(vendor)

        assert not isinstance(raised.value, SocksRefusedError | ProxyConnectionError)
        assert classify_upstream_error(raised.value, ROW) == (FailureKind.UPSTREAM_ERROR, None)
        assert _reply_to_client(raised.value) == Rep.GENERAL_FAILURE
        await asyncio.wait_for(vendor.closed.wait(), 5)

    async def test_a_method_that_was_not_offered_is_an_upstream_error(
        self, vendor: FakeVendor
    ) -> None:
        vendor.method = Method.NO_AUTH

        with pytest.raises(ProxyError, match="Unexpected SOCKS authentication method") as raised:
            await _open(vendor)

        assert classify_upstream_error(raised.value, ROW) == (FailureKind.UPSTREAM_ERROR, None)

    async def test_credentials_rfc_1929_cannot_carry_fail_before_connecting(
        self, vendor: FakeVendor
    ) -> None:
        with pytest.raises(ProxyError, match="RFC 1929"):
            await open_udp_association("127.0.0.1", vendor.port, "u" * 256, "secret")

        assert not vendor.closed.is_set()


class TestPlainIp:
    @pytest.mark.parametrize(
        ("host", "plain"),
        [
            ("::ffff:10.0.0.5", "10.0.0.5"),
            ("2001:DB8::1", "2001:db8::1"),
            ("10.0.0.5", "10.0.0.5"),
            ("example.com", "example.com"),
        ],
    )
    def test_addresses_read_as_one_form(self, host: str, plain: str) -> None:
        assert plain_ip(host) == plain

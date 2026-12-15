# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The SOCKS5 codec: what each side writes, what each side reads back, and the reply each failure is refused with."""

import asyncio

import pytest

from api.core import socks5
from api.core.failure_log import RequestFailure
from api.core.socks5 import (
    Command,
    Method,
    Rep,
    Socks5Error,
    Socks5Reply,
    Socks5Request,
    UdpHeader,
    rep_for,
)
from api.core.stats import FailureKind


def _reader(data: bytes) -> asyncio.StreamReader:
    """A stream that holds ``data`` and then ends."""
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


class TestGreeting:
    async def test_a_client_offering_username_password(self) -> None:
        assert socks5.greeting() == b"\x05\x01\x02"
        assert await socks5.read_greeting(
            _reader(socks5.greeting((Method.NO_AUTH, Method.USERNAME_PASSWORD)))
        )

    @pytest.mark.parametrize("data", [b"\x05\x01\x00", b"\x05\x00", b"\x05\x02\x00\x01"])
    async def test_a_client_offering_anything_else(self, data: bytes) -> None:
        assert not await socks5.read_greeting(_reader(data))

    @pytest.mark.parametrize(
        "data", [b"\x04\x01\x02", b"\x05\x02\x02", b"\x05"], ids=["socks4", "cut", "one byte"]
    )
    async def test_not_a_greeting(self, data: bytes) -> None:
        with pytest.raises(Socks5Error):
            await socks5.read_greeting(_reader(data))

    async def test_the_servers_choice(self) -> None:
        assert socks5.method_reply(Method.USERNAME_PASSWORD) == b"\x05\x02"
        assert socks5.method_reply(Method.NO_ACCEPTABLE) == b"\x05\xff"
        assert await socks5.read_method(_reader(b"\x05\xff")) == Method.NO_ACCEPTABLE
        with pytest.raises(Socks5Error):
            await socks5.read_method(_reader(b"\x01\x02"))


class TestCredentials:
    async def test_round_trip(self) -> None:
        data = socks5.credentials("proj-cc-au-sessid-123", "secret")
        assert data == b"\x01\x15proj-cc-au-sessid-123\x06secret"
        assert await socks5.read_credentials(_reader(data)) == ("proj-cc-au-sessid-123", "secret")

    async def test_fields_of_255_bytes(self) -> None:
        username, password = "u" * 255, "p" * 255
        assert await socks5.read_credentials(_reader(socks5.credentials(username, password))) == (
            username,
            password,
        )

    @pytest.mark.parametrize(
        ("username", "password"), [("u" * 256, "p"), ("u", "é" * 128), ("", "p"), ("u", "")]
    )
    def test_fields_rfc_1929_cannot_carry(self, username: str, password: str) -> None:
        with pytest.raises(ValueError, match="RFC 1929"):
            socks5.credentials(username, password)

    async def test_bytes_that_are_not_utf8_cannot_match_a_password(self) -> None:
        assert await socks5.read_credentials(_reader(b"\x01\x01u\x02\xff\xfe")) == ("u", "��")

    @pytest.mark.parametrize("data", [b"\x05\x01u\x01p", b"\x01\x05us"], ids=["version", "cut"])
    async def test_not_a_request(self, data: bytes) -> None:
        with pytest.raises(Socks5Error):
            await socks5.read_credentials(_reader(data))

    async def test_the_status(self) -> None:
        assert socks5.auth_reply(True) == b"\x01\x00"
        assert socks5.auth_reply(False) == b"\x01\x01"
        assert await socks5.read_auth_status(_reader(b"\x01\x02")) == 2
        with pytest.raises(Socks5Error):
            await socks5.read_auth_status(_reader(b"\x05\x00"))


class TestRequest:
    @pytest.mark.parametrize(
        ("host", "wire"),
        [
            ("203.0.113.7", b"\x01\xcb\x00\x71\x07"),
            ("example.com", b"\x03\x0bexample.com"),
            ("2001:db8::1", b"\x04" + bytes.fromhex("20010db8000000000000000000000001")),
        ],
        ids=["ipv4", "name", "ipv6"],
    )
    async def test_each_address_type(self, host: str, wire: bytes) -> None:
        request = Socks5Request(Command.CONNECT, host, 443)
        data = request.to_bytes()
        assert data == b"\x05\x01\x00" + wire + b"\x01\xbb"
        assert await Socks5Request.read(_reader(data)) == request

    async def test_an_unknown_command_is_read_as_sent(self) -> None:
        request = await Socks5Request.read(_reader(b"\x05\x09\x00\x01\x7f\x00\x00\x01\x00\x50"))
        assert (request.cmd, request.host, request.port) == (9, "127.0.0.1", 80)

    async def test_an_unknown_address_type_is_answered_as_one(self) -> None:
        with pytest.raises(Socks5Error) as refused:
            await Socks5Request.read(_reader(b"\x05\x01\x00\x02\x00\x00"))
        assert refused.value.rep is Rep.ADDRESS_TYPE_NOT_SUPPORTED

    @pytest.mark.parametrize(
        "data",
        [
            b"\x04\x01\x00\x01\x7f\x00\x00\x01\x00\x50",
            b"\x05\x01\x00\x03\x00\x00\x50",
            b"\x05\x01\x00\x03\x02\xc3\xa9\x00\x50",
            b"\x05\x01\x00\x03\x10a.com\r\nX-Evil: 1\x00\x50",
            b"\x05\x01\x00\x03\x05a com\x00\x50",
            b"\x05\x01\x00\x01\x7f\x00",
        ],
        ids=[
            "version",
            "empty name",
            "name past ascii",
            "line break in name",
            "space in name",
            "cut",
        ],
    )
    async def test_not_a_request(self, data: bytes) -> None:
        with pytest.raises(Socks5Error) as refused:
            await Socks5Request.read(_reader(data))
        assert refused.value.rep is Rep.GENERAL_FAILURE

    def test_the_target_as_a_request_line_names_it(self) -> None:
        assert Socks5Request(Command.CONNECT, "example.com", 443).target == "example.com:443"
        assert Socks5Request(Command.CONNECT, "2001:db8::1", 443).target == "[2001:db8::1]:443"

    @pytest.mark.parametrize(
        ("host", "by_address"),
        [("203.0.113.7", True), ("2001:db8::1", True), ("example.com", False)],
    )
    def test_by_address(self, host: str, by_address: bool) -> None:
        assert Socks5Request(Command.CONNECT, host, 443).by_address is by_address

    def test_a_name_a_length_byte_cannot_say(self) -> None:
        with pytest.raises(ValueError, match="1 to 255"):
            Socks5Request(Command.CONNECT, ("a" * 60 + ".") * 5, 443).to_bytes()


class TestReply:
    def test_binding_nothing(self) -> None:
        assert socks5.reply(Rep.SUCCEEDED) == b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00"
        assert socks5.reply(Rep.NOT_ALLOWED) == b"\x05\x02\x00\x01\x00\x00\x00\x00\x00\x00"

    @pytest.mark.parametrize("host", ["198.51.100.4", "relay.example.net", "2001:db8::4"])
    async def test_each_bound_address_type(self, host: str) -> None:
        data = socks5.reply(Rep.SUCCEEDED, host, 40001)
        assert await socks5.read_reply(_reader(data)) == Socks5Reply(Rep.SUCCEEDED, host, 40001)

    async def test_a_refusal_is_read_with_its_code(self) -> None:
        assert (
            await socks5.read_reply(_reader(socks5.reply(Rep.CONNECTION_REFUSED)))
        ).rep == Rep.CONNECTION_REFUSED
        assert (
            await socks5.read_reply(_reader(b"\x05\x2a\x00\x01\x00\x00\x00\x00\x00\x00"))
        ).rep == 0x2A

    @pytest.mark.parametrize(
        "data", [b"\x04\x00\x00\x01\x00\x00\x00\x00\x00\x00", b"\x05\x00\x00\x01\x00"]
    )
    async def test_not_a_reply(self, data: bytes) -> None:
        with pytest.raises(Socks5Error):
            await socks5.read_reply(_reader(data))


class TestUdpHeader:
    @pytest.mark.parametrize(
        ("host", "length"),
        [("142.250.70.14", 10), ("www.google.com", 7 + 14), ("2404:6800:4006::200e", 22)],
    )
    def test_each_address_type(self, host: str, length: int) -> None:
        header = socks5.udp_header(host, 443)
        assert header[:3] == b"\x00\x00\x00" and len(header) == length
        datagram = header + b"quic"
        assert socks5.header_length(datagram) == length
        assert socks5.parse_udp_header(datagram) == UdpHeader(0, host, 443, length)
        # Exactly the header is still a whole header; one byte short is not.
        assert socks5.header_length(header) == length
        assert socks5.header_length(header[:-1]) is None

    @pytest.mark.parametrize(
        "data",
        [
            b"",
            b"\x00\x00\x00\x01",
            b"\x00\x00\x00\x02\x7f\x00\x00\x01\x01\xbb",
            b"\x00\x00\x00\x03\x0bexample",
        ],
        ids=["empty", "no address", "unknown type", "name cut"],
    )
    def test_no_header(self, data: bytes) -> None:
        assert socks5.header_length(data) is None
        assert socks5.parse_udp_header(data) is None

    def test_the_fragment_number_is_read_not_judged(self) -> None:
        datagram = b"\x00\x00\x01" + socks5.udp_header("142.250.70.14", 443)[3:] + b"quic"
        header = socks5.parse_udp_header(datagram)
        assert header is not None and header.frag == 1


def _failure(
    kind: FailureKind, *, upstream_status: int | None = None, upstream_reply: int | None = None
) -> RequestFailure:
    return RequestFailure(
        project_id="p",
        kind=kind,
        status=502,
        message="m",
        upstream_status=upstream_status,
        upstream_reply=upstream_reply,
    )


class TestRepFor:
    @pytest.mark.parametrize(
        ("kind", "rep"),
        [
            (FailureKind.INVALID_LOCATION, Rep.NOT_ALLOWED),
            (FailureKind.NO_PROXY_AVAILABLE, Rep.NOT_ALLOWED),
            (FailureKind.EXITS_AVOIDED, Rep.NOT_ALLOWED),
            (FailureKind.TRAFFIC_LIMIT_EXCEEDED, Rep.NOT_ALLOWED),
            (FailureKind.PREFLIGHT_MISMATCH, Rep.NOT_ALLOWED),
            (FailureKind.ALL_PROXIES_QUARANTINED, Rep.GENERAL_FAILURE),
            (FailureKind.UPSTREAM_TIMEOUT, Rep.TTL_EXPIRED),
            (FailureKind.UPSTREAM_UNREACHABLE, Rep.NETWORK_UNREACHABLE),
            (FailureKind.UPSTREAM_REJECTED, Rep.NOT_ALLOWED),
            (FailureKind.UPSTREAM_ERROR, Rep.GENERAL_FAILURE),
            (FailureKind.INTERRUPTED, Rep.GENERAL_FAILURE),
            (FailureKind.CLIENT_CLOSED, Rep.GENERAL_FAILURE),
            (FailureKind.INTERCEPTED_REQUEST_FAILED, Rep.GENERAL_FAILURE),
        ],
    )
    def test_each_kind(self, kind: FailureKind, rep: Rep) -> None:
        assert rep_for(_failure(kind)) is rep

    @pytest.mark.parametrize(
        ("upstream_status", "upstream_reply", "rep"),
        [
            (None, Rep.CONNECTION_REFUSED, Rep.CONNECTION_REFUSED),
            (None, Rep.HOST_UNREACHABLE, Rep.HOST_UNREACHABLE),
            (None, 0x5B, Rep.GENERAL_FAILURE),
            (403, None, Rep.NOT_ALLOWED),
            (407, None, Rep.NOT_ALLOWED),
            (502, None, Rep.HOST_UNREACHABLE),
            (None, None, Rep.NOT_ALLOWED),
        ],
        ids=[
            "socks refused",
            "socks unreachable",
            "not a socks5 code",
            "http 403",
            "http 407",
            "http 502",
            "auth",
        ],
    )
    def test_a_vendors_refusal(
        self, upstream_status: int | None, upstream_reply: int | None, rep: Rep
    ) -> None:
        failure = _failure(
            FailureKind.UPSTREAM_REJECTED,
            upstream_status=upstream_status,
            upstream_reply=upstream_reply,
        )
        assert rep_for(failure) is rep

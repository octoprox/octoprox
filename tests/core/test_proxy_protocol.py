# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The PROXY protocol version 1 reader: the client's address from the header, and the bytes after it left in place.

A version 2 header is told apart by its signature alone, so its warning can say which version the front end sent.
"""

import asyncio

import pytest

from api.core.proxy_protocol import (
    MAX_HEADER_BYTES,
    V2_SIGNATURE,
    MalformedHeaderError,
    MissingHeaderError,
    Version2HeaderError,
    read_header,
)

# The longest header the spec allows, its own example: 107 bytes.
LONGEST_UNKNOWN = b"PROXY UNKNOWN ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff 65535 65535\r\n"
# A TCP6 header of exactly 107 bytes: an address written with its last 32 bits as IPv4.
LONGEST_TCP6 = b"PROXY TCP6 ffff:ffff:ffff:ffff:ffff:ffff:255.255.255.255 ffff:ffff:ffff:ffff:ffff:ffff:ffff:f 65535 65535\r\n"
# A version 2 header as an AWS NLB sends one: the signature, version 2 command PROXY, TCP over IPv4, its 12 address
# bytes (192.0.2.7 to 172.18.0.5, port 51234 to 8080).
V2_HEADER = (
    V2_SIGNATURE + b"\x21\x11\x00\x0c" + bytes([192, 0, 2, 7, 172, 18, 0, 5]) + b"\xc8\x22\x1f\x90"
)


def _reader(data: bytes, *, eof: bool = True) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    if eof:
        reader.feed_eof()
    return reader


async def _read(data: bytes) -> tuple[str, int] | None:
    return await read_header(_reader(data))


class TestHeaders:
    async def test_tcp4_gives_the_source_address_and_port(self) -> None:
        assert await _read(b"PROXY TCP4 192.0.2.7 172.18.0.5 51234 8080\r\n") == (
            "192.0.2.7",
            51234,
        )

    async def test_port_0_is_taken(self) -> None:
        assert await _read(b"PROXY TCP4 192.0.2.7 172.18.0.5 0 8080\r\n") == ("192.0.2.7", 0)

    async def test_tcp6_gives_the_source_address_in_its_canonical_text(self) -> None:
        header = b"PROXY TCP6 2001:DB8:0:0::7 2001:db8::1 443 8080\r\n"
        assert await _read(header) == ("2001:db8::7", 443)

    @pytest.mark.parametrize(
        "header", [b"PROXY UNKNOWN\r\n", LONGEST_UNKNOWN], ids=["bare", "with_fields"]
    )
    async def test_unknown_names_no_client(self, header: bytes) -> None:
        """The front end could not tell the client's address: the peer's own stands."""
        assert await _read(header) is None

    async def test_107_bytes_are_taken_and_108_refused(self) -> None:
        assert len(LONGEST_TCP6) == len(LONGEST_UNKNOWN) == MAX_HEADER_BYTES
        assert await _read(LONGEST_TCP6) == ("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", 65535)
        for header in (LONGEST_UNKNOWN, LONGEST_TCP6):
            with pytest.raises(MalformedHeaderError):
                await _read(header[:-2] + b"0\r\n")

    async def test_a_header_followed_by_a_socks5_greeting_returns_at_once_and_leaves_the_greeting(
        self,
    ) -> None:
        """Read in steps: waiting for 107 bytes would hold a 3-byte greeting for the whole time limit."""
        reader = _reader(b"PROXY TCP4 192.0.2.7 172.18.0.5 51234 8080\r\n\x05\x01\x02", eof=False)
        assert await asyncio.wait_for(read_header(reader), 1) == ("192.0.2.7", 51234)
        assert await reader.readexactly(3) == b"\x05\x01\x02"


class TestMalformed:
    @pytest.mark.parametrize(
        "header",
        [
            b"PROXY TCP4 192.0.2.7 172.18.0.5 51234 8080\n",
            b"PROXY TCP4 192.0.2.7 172.18.0.5 51234 8080 \r\n",
            b"PROXY TCP4 192.0.2.7 172.18.0.5 51234\r\n",
            b"PROXY TCP4  192.0.2.7 172.18.0.5 51234 8080\r\n",
            b"PROXY \r\n",
            b"PROXY UDP4 192.0.2.7 172.18.0.5 51234 8080\r\n",
            b"PROXY TCP4 2001:db8::7 172.18.0.5 51234 8080\r\n",
            b"PROXY TCP6 192.0.2.7 2001:db8::1 51234 8080\r\n",
            b"PROXY TCP4 192.0.2.300 172.18.0.5 51234 8080\r\n",
            b"PROXY TCP4 client.example 172.18.0.5 51234 8080\r\n",
            b"PROXY TCP4 192.0.2.7 172.18.0.5 65536 8080\r\n",
            b"PROXY TCP4 192.0.2.7 172.18.0.5 51234 -1\r\n",
            b"PROXY TCP4 192.0.2.7 172.18.0.5 +5 8080\r\n",
            b"PROXY TCP4 192.0.2.7 172.18.0.5 0080 8080\r\n",
            b"PROXY TCP4 192.0.2.7 172.18.0.5 51234 08080\r\n",
            b"PROXY TCP6 fe80::1%eth0 2001:db8::1 51234 8080\r\n",
            b"PROXY TCP6 2001:db8::7 fe80::1%\x1b[31m 51234 8080\r\n",
        ],
        ids=[
            "bare_lf",
            "trailing_space",
            "five_fields",
            "double_space",
            "nothing_after",
            "unknown_family",
            "ipv6_in_tcp4",
            "ipv4_in_tcp6",
            "bad_ipv4",
            "a_name",
            "port_too_high",
            "negative_port",
            "signed_port",
            "source_port_leading_zero",
            "destination_port_leading_zero",
            "source_zone",
            "destination_zone",
        ],
    )
    async def test_is_refused(self, header: bytes) -> None:
        with pytest.raises(MalformedHeaderError):
            await _read(header)

    async def test_a_close_before_the_line_end(self) -> None:
        with pytest.raises(MalformedHeaderError):
            await _read(b"PROXY TCP4 192.0.2.7")

    async def test_no_line_end_within_the_streams_limit(self) -> None:
        with pytest.raises(MalformedHeaderError):
            await _read(b"PROXY TCP4 " + b"9" * 70_000)


class TestMissing:
    @pytest.mark.parametrize(
        "opening",
        [
            b"\x05\x01\x02",
            b"CONNECT example.com:443 HTTP/1.1\r\n\r\n",
            b"GET http://example.com/ HTTP/1.1\r\n\r\n",
            b"PUT http://example.com/ HTTP/1.1\r\n\r\n",
            b"PATCH http://example.com/ HTTP/1.1\r\n\r\n",
            b"POST http://example.com/" + b"a" * 200 + b" HTTP/1.1\r\n\r\n",
            b"\r\nGET http://example.com/ HTTP/1.1\r\n\r\n",
            b"\r\n\r\nGET http://example.com/ HTTP/1.1\r\n\r\n",
        ],
        ids=[
            "socks5",
            "connect",
            "get",
            "put",
            "patch",
            "long_post",
            "blank_line_then_get",
            "two_blank_lines_then_get",
        ],
    )
    async def test_a_clients_own_opening(self, opening: bytes) -> None:
        """Told apart from a broken header, a long POST line included, so the warning names the front end's fault."""
        with pytest.raises(MissingHeaderError):
            await _read(opening)

    async def test_a_close_before_any_byte_is_neither(self) -> None:
        with pytest.raises(asyncio.IncompleteReadError):
            await _read(b"")


class TestVersion2:
    async def test_a_header_is_told_apart(self) -> None:
        with pytest.raises(Version2HeaderError):
            await _read(V2_HEADER)

    async def test_the_signature_is_enough_and_the_rest_is_never_waited_for(self) -> None:
        """Read only as far as the signature, under the connection's time limit, as a version 1 header is."""
        reader = _reader(V2_SIGNATURE, eof=False)
        with pytest.raises(Version2HeaderError):
            await asyncio.wait_for(read_header(reader), 1)

    async def test_a_close_within_the_signature_is_malformed(self) -> None:
        with pytest.raises(MalformedHeaderError):
            await _read(V2_SIGNATURE[:7])

    async def test_a_clients_own_opening_stops_the_read_at_its_first_byte_that_differs(
        self,
    ) -> None:
        reader = _reader(b"\r\nGET", eof=False)
        with pytest.raises(MissingHeaderError):
            await asyncio.wait_for(read_header(reader), 1)
        assert await reader.readexactly(2) == b"ET"

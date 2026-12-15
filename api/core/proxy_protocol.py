# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""PROXY protocol version 1 on the proxy port: the client's address, which a front end such as nginx writes first.

With ``proxy_protocol_enabled`` on, the gateway's listener is a :class:`ProxyProtocolServer`, and every connection to it
must open with a header; the address in it stands for the client from then on.
"""

from __future__ import annotations

import asyncio
import ipaddress
from functools import cached_property
from typing import TYPE_CHECKING, NoReturn

import structlog

from api.core.logging import RareWarning
from api.core.proxy_server import ProxyServer

if TYPE_CHECKING:
    from api.core.proxy_server import ClientAddress

logger = structlog.get_logger()

# What every header starts with, and the longest one the spec allows, its CRLF included.
SIGNATURE = b"PROXY "
MAX_HEADER_BYTES = 107
# What a version 2 header starts with: never read, only told apart, so its warning can name the front end's version.
V2_SIGNATURE = b"\r\n\r\n\x00\r\nQUIT\n"
# The families a header may name, each with its address type.
_FAMILIES: dict[bytes, type[ipaddress.IPv4Address | ipaddress.IPv6Address]] = {
    b"TCP4": ipaddress.IPv4Address,
    b"TCP6": ipaddress.IPv6Address,
}
_MAX_PORT = 65535


class ProxyHeaderError(Exception):
    """A connection that did not open with a usable PROXY protocol header."""


class MissingHeaderError(ProxyHeaderError):
    """The connection opened with a client's own bytes, such as a SOCKS5 greeting or an HTTP request line."""


class MalformedHeaderError(ProxyHeaderError):
    """A header that breaks the version 1 format, is too long, or was cut short."""


class Version2HeaderError(ProxyHeaderError):
    """A version 2 header, as an AWS NLB sends: a front end's header in a version this reader does not take."""


async def read_header(reader: asyncio.StreamReader) -> ClientAddress | None:
    """The client's address and port from the version 1 header opening ``reader``; None for ``PROXY UNKNOWN``.

    Read in steps, never by waiting for the longest header, so a short one followed by a 3-byte SOCKS5 greeting returns at
    once. The bytes after the header stay in ``reader``.

    Raises:
        asyncio.IncompleteReadError: the connection closed before its first byte.
        MissingHeaderError: the connection opened with something else.
        MalformedHeaderError: the header breaks the format, or the connection closed within a version 2 signature.
        Version2HeaderError: the connection opened with a version 2 signature.
    """
    first = await reader.readexactly(1)
    if first == V2_SIGNATURE[:1]:
        await _refuse_version_2(reader)
    if first != SIGNATURE[:1]:
        raise MissingHeaderError("the first byte is not P")
    try:
        line = SIGNATURE[:1] + await reader.readuntil(b"\n")
    except asyncio.LimitOverrunError as e:
        raise MalformedHeaderError("no line end within the stream's limit") from e
    except asyncio.IncompleteReadError as e:
        raise MalformedHeaderError("closed before the line end") from e
    # Before the length: a long POST line is a client's own request, not a broken header.
    if not line.startswith(SIGNATURE):
        raise MissingHeaderError("the first line is not a PROXY header")
    if len(line) > MAX_HEADER_BYTES or not line.endswith(b"\r\n"):
        raise MalformedHeaderError("longer than 107 bytes or not ending in CRLF")
    fields = line[:-2].split(b" ")
    if fields[1] == b"UNKNOWN":
        return None
    family = _FAMILIES.get(fields[1])
    if family is None or len(fields) != 6:
        raise MalformedHeaderError("not PROXY TCP4 or TCP6 with four fields")
    source, destination, source_port, destination_port = fields[2:]
    # A zone ID ("fe80::1%eth0") is no part of the format, and its bytes would reach the logs as sent.
    if b"%" in source or b"%" in destination:
        raise MalformedHeaderError("an address with a zone ID")
    try:
        host = family(source.decode("ascii"))
        family(destination.decode("ascii"))
    except ValueError as e:
        raise MalformedHeaderError("an address not of the family named") from e
    if not (_is_port(source_port) and _is_port(destination_port)):
        raise MalformedHeaderError("a port out of range or with a leading zero")
    return str(host), int(source_port)


def _is_port(field: bytes) -> bool:
    """Whether ``field`` is a port as the spec writes one: decimal, 0-65535, with no leading zero."""
    return field.isdigit() and int(field) <= _MAX_PORT and b"%d" % int(field) == field


async def _refuse_version_2(reader: asyncio.StreamReader) -> NoReturn:
    """Read the rest of a version 2 signature after its first byte, ``\\r``, one byte at a time: a client's own opening,
    such as an HTTP request after a blank line, stops the read at its first byte that differs.

    Raises:
        Version2HeaderError: the whole signature arrived.
        MissingHeaderError: a byte differs from it.
        MalformedHeaderError: the connection closed within it.
    """
    for expected in V2_SIGNATURE[1:]:
        try:
            byte = await reader.readexactly(1)
        except asyncio.IncompleteReadError as e:
            raise MalformedHeaderError("closed within the version 2 signature") from e
        if byte[0] != expected:
            raise MissingHeaderError("the opening is not a PROXY header")
    raise Version2HeaderError("a version 2 signature")


class ProxyProtocolServer(ProxyServer):
    """The proxy listener behind a front end that opens every connection with a PROXY protocol header, as the bundled
    cluster's nginx does; the client's address in it stands for the peer's.

    A connection without a header, or with a version 2 one, is closed, and each is warned of at most once a minute: the
    front end sends none, or a version this reader does not take. One that sends a malformed header or none within
    ``connection_timeout`` is closed too.
    """

    @cached_property
    def _missing_header(self) -> RareWarning:
        return RareWarning(
            "No PROXY protocol header on a proxy connection: is proxy_protocol on in nginx.conf, and was nginx "
            "recreated?",
            setting="OCTOPROX_PROXY_PROTOCOL_ENABLED",
        )

    @cached_property
    def _version_2_header(self) -> RareWarning:
        # Not the nginx.conf question: the bundled nginx sends version 1, so the sender is likely a balancer of one's own.
        return RareWarning(
            "The front end sent PROXY protocol version 2, which the gateway does not read: only version 1 is read, "
            "as the bundled nginx sends it. A balancer that sends only version 2, such as an AWS NLB, needs proxy "
            "protocol off on the gateways and on the balancer",
            setting="OCTOPROX_PROXY_PROTOCOL_ENABLED",
        )

    async def start(self) -> None:
        """Start listening, and say that every connection must open with a header."""
        await super().start()
        logger.info(
            "Proxy port takes only connections that open with a PROXY protocol header",
            setting="OCTOPROX_PROXY_PROTOCOL_ENABLED",
        )

    async def _client_address(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> ClientAddress | None:
        """The address in the header the front end sent, the peer's own for ``PROXY UNKNOWN``; None closes."""
        peer = await super()._client_address(client_reader, client_writer)
        try:
            async with asyncio.timeout(self._timeout):
                address = await read_header(client_reader)
        except asyncio.IncompleteReadError:
            # Closed before any byte, as a balancer's port check does.
            return None
        except MissingHeaderError:
            self._missing_header.warn(front_addr=peer)
            return None
        except Version2HeaderError:
            self._version_2_header.warn(front_addr=peer)
            return None
        except MalformedHeaderError as e:
            logger.debug("Malformed PROXY protocol header", error=str(e), front_addr=peer)
            return None
        except TimeoutError:
            logger.debug("No PROXY protocol header within the connection timeout", front_addr=peer)
            return None
        return address or peer

    def _stray_proxy_header(self, client_addr: ClientAddress) -> None:
        """A second header, behind the front end's: a client's own, answered 400 with no warning."""

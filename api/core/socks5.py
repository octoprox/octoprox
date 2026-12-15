# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""SOCKS5 on the wire (RFC 1928, with RFC 1929 username/password auth): both directions, and the UDP datagram header.

Bytes in, bytes out. Which methods to offer, what to refuse and when to close is the caller's to decide; the gateway's
listener serves the server side, and Octoprox's own vendor associations speak the client side.
"""

from __future__ import annotations

import asyncio
import ipaddress
from dataclasses import dataclass
from enum import IntEnum
from typing import TYPE_CHECKING

from api.core.stats import FailureKind

if TYPE_CHECKING:
    from api.core.failure_log import RequestFailure

VERSION = 0x05
# RFC 1929's sub-negotiation has a version of its own; any status but 0 is a refusal.
AUTH_VERSION = 0x01
AUTH_SUCCESS = 0x00
AUTH_FAILURE = 0x01
# The longest username, password or name a length byte can say.
MAX_FIELD_BYTES = 255
# The bound address of a reply that binds nothing the client needs to know.
UNBOUND_HOST = "0.0.0.0"

# The fixed part of a UDP datagram's header: RSV (two bytes) and FRAG, all zero.
_UDP_PREFIX = b"\x00\x00\x00"
# The bytes a name may hold: visible ASCII, no space.
_VISIBLE_ASCII_FIRST = 0x21
_VISIBLE_ASCII_LAST = 0x7E


class Method(IntEnum):
    """RFC 1928 authentication methods."""

    NO_AUTH = 0x00
    GSSAPI = 0x01
    USERNAME_PASSWORD = 0x02
    NO_ACCEPTABLE = 0xFF


class Command(IntEnum):
    """RFC 1928 request commands."""

    CONNECT = 0x01
    BIND = 0x02
    UDP_ASSOCIATE = 0x03


class AddressType(IntEnum):
    """RFC 1928 address types (ATYP)."""

    IPV4 = 0x01
    DOMAIN = 0x03
    IPV6 = 0x04


class Rep(IntEnum):
    """RFC 1928 reply codes."""

    SUCCEEDED = 0x00
    GENERAL_FAILURE = 0x01
    NOT_ALLOWED = 0x02
    NETWORK_UNREACHABLE = 0x03
    HOST_UNREACHABLE = 0x04
    CONNECTION_REFUSED = 0x05
    TTL_EXPIRED = 0x06
    COMMAND_NOT_SUPPORTED = 0x07
    ADDRESS_TYPE_NOT_SUPPORTED = 0x08


class Socks5Error(Exception):
    """Bytes that break RFC 1928 or 1929, or a peer that closed mid-message; ``rep`` is what a server answers such a request with."""

    def __init__(self, message: str, rep: Rep = Rep.GENERAL_FAILURE) -> None:
        super().__init__(message)
        self.rep = rep


# The reply each kind of failure is refused with, but a vendor's refusal (rep_for); anything else is a general failure.
_REPS: dict[FailureKind, Rep] = {
    FailureKind.INVALID_LOCATION: Rep.NOT_ALLOWED,
    FailureKind.NO_PROXY_AVAILABLE: Rep.NOT_ALLOWED,
    FailureKind.EXITS_AVOIDED: Rep.NOT_ALLOWED,
    FailureKind.TRAFFIC_LIMIT_EXCEEDED: Rep.NOT_ALLOWED,
    FailureKind.PREFLIGHT_MISMATCH: Rep.NOT_ALLOWED,
    FailureKind.ALL_PROXIES_QUARANTINED: Rep.GENERAL_FAILURE,
    # RFC 1928 has no timeout code; TTL expired is the one clients read as one.
    FailureKind.UPSTREAM_TIMEOUT: Rep.TTL_EXPIRED,
    FailureKind.UPSTREAM_UNREACHABLE: Rep.NETWORK_UNREACHABLE,
}


def rep_for(failure: RequestFailure) -> Rep:
    """The reply a SOCKS5 client is refused with for ``failure``.

    A vendor that refused in SOCKS5 passes its own code through; one that refused in HTTP is not allowed (4xx) or host
    unreachable (5xx), and one that refused the credentials or methods is not allowed.
    """
    if failure.kind is FailureKind.UPSTREAM_REJECTED:
        if failure.upstream_reply:
            try:
                return Rep(failure.upstream_reply)
            except ValueError:
                return Rep.GENERAL_FAILURE
        if failure.upstream_status is not None and failure.upstream_status >= 500:
            return Rep.HOST_UNREACHABLE
        return Rep.NOT_ALLOWED
    return _REPS.get(failure.kind, Rep.GENERAL_FAILURE)


# --- Addresses ---------------------------------------------------------------


def encode_address(host: str, port: int) -> bytes:
    """ATYP, address and port of ``host:port``: an IP literal as an address (ATYP 1 or 4), anything else as a name (ATYP 3).

    Raises:
        ValueError: the name is empty, not IDNA-encodable, or longer than 255 bytes.
    """
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        name = host.encode("idna")
        if not 0 < len(name) <= MAX_FIELD_BYTES:
            raise ValueError(
                f"A SOCKS5 name takes 1 to {MAX_FIELD_BYTES} bytes, not {len(name)}"
            ) from None
        return bytes((AddressType.DOMAIN, len(name))) + name + port.to_bytes(2, "big")
    atyp = AddressType.IPV4 if ip.version == 4 else AddressType.IPV6
    return bytes((atyp,)) + ip.packed + port.to_bytes(2, "big")


def host_port(host: str, port: int) -> str:
    """``host:port`` as a request line writes it, an IPv6 address bracketed."""
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


async def _read(reader: asyncio.StreamReader, size: int) -> bytes:
    try:
        return await reader.readexactly(size)
    except asyncio.IncompleteReadError as e:
        raise Socks5Error("The peer closed the connection mid-message") from e


async def _read_address(reader: asyncio.StreamReader, atyp: int) -> tuple[str, int]:
    """The address and port that follow an ATYP byte."""
    if atyp == AddressType.IPV4:
        host = str(ipaddress.IPv4Address(await _read(reader, 4)))
    elif atyp == AddressType.IPV6:
        host = str(ipaddress.IPv6Address(await _read(reader, 16)))
    elif atyp == AddressType.DOMAIN:
        (length,) = await _read(reader, 1)
        host = _decode_name(await _read(reader, length))
    else:
        raise Socks5Error(f"Unknown address type {atyp:#04x}", Rep.ADDRESS_TYPE_NOT_SUPPORTED)
    return host, int.from_bytes(await _read(reader, 2), "big")


def _decode_name(raw: bytes) -> str:
    """A name as sent, which must be visible ASCII.

    It goes on into request lines and logs, where a space or a line break would end its field; IDNs travel as ``xn--``.
    """
    if not raw or not all(_VISIBLE_ASCII_FIRST <= byte <= _VISIBLE_ASCII_LAST for byte in raw):
        raise Socks5Error(f"Not a host name: {raw!r}")
    return raw.decode("ascii")


# --- Server side -------------------------------------------------------------


async def read_greeting(reader: asyncio.StreamReader) -> bool:
    """Read a client's greeting (VER, NMETHODS, METHODS); whether it offered username/password auth."""
    version, count = await _read(reader, 2)
    if version != VERSION:
        raise Socks5Error(f"Not a SOCKS5 greeting: version {version}")
    return Method.USERNAME_PASSWORD in await _read(reader, count)


def method_reply(method: Method) -> bytes:
    """The server's choice of method; ``Method.NO_ACCEPTABLE`` refuses every one offered."""
    return bytes((VERSION, method))


async def read_credentials(reader: asyncio.StreamReader) -> tuple[str, str]:
    """Read an RFC 1929 request: the username and password, up to 255 bytes each, as UTF-8 (undecodable bytes replaced)."""
    version, length = await _read(reader, 2)
    if version != AUTH_VERSION:
        raise Socks5Error(f"Not an RFC 1929 request: version {version}")
    username = await _read(reader, length)
    (length,) = await _read(reader, 1)
    password = await _read(reader, length)
    return username.decode("utf-8", "replace"), password.decode("utf-8", "replace")


def auth_reply(success: bool) -> bytes:
    """The server's RFC 1929 status; a client refused is then closed on."""
    return bytes((AUTH_VERSION, AUTH_SUCCESS if success else AUTH_FAILURE))


@dataclass(frozen=True)
class Socks5Request:
    """A request: its command, kept as the number sent so an unknown one can be answered, and its destination."""

    cmd: int
    host: str
    port: int

    @classmethod
    async def read(cls, reader: asyncio.StreamReader) -> Socks5Request:
        """Read a client's request (VER, CMD, RSV, ATYP, DST.ADDR, DST.PORT).

        Raises:
            Socks5Error: not a SOCKS5 request, or an address type other than 1, 3 or 4, whose ``rep`` says so.
        """
        version, cmd, _rsv, atyp = await _read(reader, 4)
        if version != VERSION:
            raise Socks5Error(f"Not a SOCKS5 request: version {version}")
        host, port = await _read_address(reader, atyp)
        return cls(cmd, host, port)

    def to_bytes(self) -> bytes:
        """The request as a client sends it; the destination as :func:`encode_address` encodes it."""
        return bytes((VERSION, self.cmd, 0x00)) + encode_address(self.host, self.port)

    @property
    def target(self) -> str:
        """The destination as ``host:port``."""
        return host_port(self.host, self.port)

    @property
    def by_address(self) -> bool:
        """Whether the destination is an IP address, as a client that resolved the name itself sends."""
        try:
            ipaddress.ip_address(self.host)
        except ValueError:
            return False
        return True


def reply(rep: Rep, host: str = UNBOUND_HOST, port: int = 0) -> bytes:
    """The server's reply to a request (VER, REP, RSV, ATYP, BND.ADDR, BND.PORT)."""
    return bytes((VERSION, rep, 0x00)) + encode_address(host, port)


# --- Client side -------------------------------------------------------------


def greeting(methods: tuple[Method, ...] = (Method.USERNAME_PASSWORD,)) -> bytes:
    """A client's greeting offering ``methods``."""
    return bytes((VERSION, len(methods), *methods))


async def read_method(reader: asyncio.StreamReader) -> int:
    """Read the server's choice of method; ``Method.NO_ACCEPTABLE`` when it refused every one offered."""
    version, method = await _read(reader, 2)
    if version != VERSION:
        raise Socks5Error(f"Not a SOCKS5 answer: version {version}")
    return method


def credentials(username: str, password: str) -> bytes:
    """A client's RFC 1929 request.

    Raises:
        ValueError: the username or password is empty or longer than 255 bytes in UTF-8.
    """
    fields = [username.encode(), password.encode()]
    if not all(0 < len(field) <= MAX_FIELD_BYTES for field in fields):
        raise ValueError(
            f"RFC 1929 takes a username and a password of 1 to {MAX_FIELD_BYTES} bytes each"
        )
    return bytes((AUTH_VERSION,)) + b"".join(bytes((len(field),)) + field for field in fields)


async def read_auth_status(reader: asyncio.StreamReader) -> int:
    """Read the server's RFC 1929 status: ``AUTH_SUCCESS``, or any other number for a refusal."""
    version, status = await _read(reader, 2)
    if version != AUTH_VERSION:
        raise Socks5Error(f"Not an RFC 1929 answer: version {version}")
    return status


@dataclass(frozen=True)
class Socks5Reply:
    """A server's reply: the code as sent, and the bound address (BND)."""

    rep: int
    host: str
    port: int


async def read_reply(reader: asyncio.StreamReader) -> Socks5Reply:
    """Read the server's reply to a request, whatever its code."""
    version, rep, _rsv, atyp = await _read(reader, 4)
    if version != VERSION:
        raise Socks5Error(f"Not a SOCKS5 reply: version {version}")
    host, port = await _read_address(reader, atyp)
    return Socks5Reply(rep, host, port)


# --- UDP datagrams -----------------------------------------------------------


def udp_header(host: str, port: int) -> bytes:
    """The header a UDP datagram to or from ``host:port`` starts with: RSV, FRAG 0, then the address."""
    return _UDP_PREFIX + encode_address(host, port)


def header_length(data: bytes) -> int | None:
    """How many bytes of ``data`` are its UDP header; None for an unknown address type or a datagram shorter than that.

    Checks only what the length needs: RSV and FRAG are the caller's to check.
    """
    if len(data) < 5:
        return None
    atyp = data[3]
    if atyp == AddressType.IPV4:
        length = 10
    elif atyp == AddressType.IPV6:
        length = 22
    elif atyp == AddressType.DOMAIN:
        length = 7 + data[4]
    else:
        return None
    return length if len(data) >= length else None


@dataclass(frozen=True)
class UdpHeader:
    """A UDP datagram's header: its fragment number, the address it names, and its length."""

    frag: int
    host: str
    port: int
    length: int


def parse_udp_header(data: bytes) -> UdpHeader | None:
    """The header ``data`` starts with; None when :func:`header_length` finds none or its name is no host name."""
    length = header_length(data)
    if length is None:
        return None
    atyp = data[3]
    if atyp == AddressType.IPV4:
        host = str(ipaddress.IPv4Address(data[4:8]))
    elif atyp == AddressType.IPV6:
        host = str(ipaddress.IPv6Address(data[4:20]))
    else:
        try:
            host = _decode_name(data[5 : length - 2])
        except Socks5Error:
            return None
    return UdpHeader(data[2], host, int.from_bytes(data[length - 2 : length], "big"), length)

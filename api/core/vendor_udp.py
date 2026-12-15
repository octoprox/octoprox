# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Octoprox's own SOCKS5 UDP ASSOCIATE with a vendor: the control connection its relay lives as long as, and where the relay takes datagrams.

python-socks only ever sends CONNECT, so this speaks :mod:`api.core.socks5`'s client side itself. It fails with the
errors python-socks and :mod:`api.core.http_tunnel` fail with, so the failure log classifies a vendor association's
failures as it does any upstream's.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass

import structlog
from python_socks import ProxyConnectionError, ProxyError

from api.core import socks5
from api.core.http_tunnel import UpstreamRefusalError
from api.core.socks5 import Command, Method, Rep, Socks5Reply, Socks5Request

logger = structlog.get_logger()

# What a vendor's reply code says, worded as python-socks words it.
_REPLY_MESSAGES: dict[int, str] = {
    Rep.GENERAL_FAILURE: "General SOCKS server failure",
    Rep.NOT_ALLOWED: "Connection not allowed by ruleset",
    Rep.NETWORK_UNREACHABLE: "Network unreachable",
    Rep.HOST_UNREACHABLE: "Host unreachable",
    Rep.CONNECTION_REFUSED: "Connection refused by destination host",
    Rep.TTL_EXPIRED: "TTL expired",
    Rep.COMMAND_NOT_SUPPORTED: "Command not supported or protocol error",
    Rep.ADDRESS_TYPE_NOT_SUPPORTED: "Address type not supported",
}


class SocksRefusedError(UpstreamRefusalError):
    """A SOCKS5 upstream refused what Octoprox asked of it, worded as python-socks words it.

    ``error_code`` is the reply code it refused the request with, None when it refused the methods offered or the credentials.
    """

    @property
    def socks_reply(self) -> int | None:
        return self.error_code


@dataclass(frozen=True)
class VendorAssociation:
    """A vendor's UDP association: the control connection it lives as long as, and the relay ``(ip, port)`` datagrams go to."""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    relay: tuple[str, int]

    def close(self) -> None:
        """End the association: the vendor drops its relay with the control connection; a second call does nothing."""
        self.writer.close()


async def open_udp_association(
    host: str,
    port: int,
    username: str,
    password: str,
    *,
    on_connected: Callable[[], None] | None = None,
) -> VendorAssociation:
    """A UDP association with the SOCKS5 server at ``host:port``, authenticated with RFC 1929; no deadline of its own.

    The control connection is kept alive as every relayed leg is, so a vendor that vanished ends the association. The
    relay is the reply's bound address when that is a global unicast IP; otherwise (unspecified, private, loopback,
    link-local, CGNAT, multicast, or a name resolving to one) the vendor's own address with the bound port.
    ``on_connected`` is called once the connection to the server is open, before the greeting is sent.

    Raises:
        ProxyConnectionError: the server could not be reached, as python-socks raises it.
        SocksRefusedError: the server refused the methods offered, the credentials or the request.
        ProxyError: the server's answer was not SOCKS5, or the credentials do not fit RFC 1929.
    """
    try:
        credentials = socks5.credentials(username, password)
    except ValueError as e:
        raise ProxyError(str(e)) from e
    # proxy_server imports this module, so its helper is looked up here rather than at import.
    from api.core.proxy_server import keep_alive

    try:
        reader, writer = await asyncio.open_connection(host, port)
    except OSError as e:
        raise ProxyConnectionError(
            e.errno, f"Could not connect to proxy {host}:{port} [{e.strerror}]"
        ) from e
    keep_alive(writer)
    if on_connected is not None:
        on_connected()
    try:
        reply = await _associate(reader, writer, credentials)
        return VendorAssociation(reader, writer, await _relay_address(reply, writer))
    except socks5.Socks5Error as e:
        writer.transport.abort()
        raise ProxyError(str(e)) from e
    except BaseException:
        writer.transport.abort()
        raise


def plain_ip(host: str) -> str:
    """An IP address in its canonical text, one a dual-stack socket mapped into IPv6 as plain IPv4; anything else as it is."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ip)


async def _associate(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, credentials: bytes
) -> Socks5Reply:
    """Greet, authenticate and ask for a UDP association from any client address; the server's successful reply."""
    writer.write(socks5.greeting())
    await writer.drain()
    method = await socks5.read_method(reader)
    if method == Method.NO_ACCEPTABLE:
        raise SocksRefusedError("No acceptable authentication methods were offered")
    if method != Method.USERNAME_PASSWORD:
        raise ProxyError(f"Unexpected SOCKS authentication method: {method:#04x}")
    writer.write(credentials)
    await writer.drain()
    status = await socks5.read_auth_status(reader)
    if status != socks5.AUTH_SUCCESS:
        raise SocksRefusedError(
            f"Username and password authentication failure (status {status:#04x})"
        )
    writer.write(Socks5Request(Command.UDP_ASSOCIATE, socks5.UNBOUND_HOST, 0).to_bytes())
    await writer.drain()
    reply = await socks5.read_reply(reader)
    if reply.rep != Rep.SUCCEEDED:
        raise SocksRefusedError(_REPLY_MESSAGES.get(reply.rep, "Unknown error"), reply.rep)
    if not reply.port:
        raise ProxyError("The SOCKS5 server named no relay port")
    return reply


async def _relay_address(reply: Socks5Reply, writer: asyncio.StreamWriter) -> tuple[str, int]:
    """Where the vendor's relay takes datagrams: the bound address when it is global unicast, else the vendor's own."""
    relay = await _global_unicast(reply.host, reply.port)
    if relay is None:
        relay = plain_ip(writer.get_extra_info("peername")[0])
        logger.debug(
            "SOCKS5 relay address replaced by the server's own",
            bound=socks5.host_port(reply.host, reply.port),
            relay=socks5.host_port(relay, reply.port),
        )
    return relay, reply.port


async def _global_unicast(host: str, port: int) -> str | None:
    """``host``, a name resolved first, as a global unicast IP; None for any other address or a name that does not resolve."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        try:
            found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_DGRAM)
        except OSError:
            return None
        host = str(found[0][4][0])
    ip = ipaddress.ip_address(plain_ip(host))
    return str(ip) if ip.is_global and not ip.is_multicast else None

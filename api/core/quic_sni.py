# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The site name (TLS SNI) a client's QUIC connection asks for, read from copies of its first Initial packets.

Initial packets are protected with keys anyone can derive from the client's Destination Connection ID (RFC 9001
section 5.2, RFC 9369 section 3.3 for QUIC v2), so the relay can read the ClientHello they carry without taking part
in the connection. Reading is passive: nothing is altered, delayed or sent. aioquic does the cryptography and is
imported on first use, so importing this module does not load it; the gateway's UDP relay loads it as it starts,
which keeps that import out of datagram callbacks.
"""

from __future__ import annotations

import heapq
import re
from typing import TYPE_CHECKING

from api.tunnel.sniff import sni_from_client_hello

if TYPE_CHECKING:
    from aioquic.buffer import Buffer  # type: ignore[attr-defined]
    from aioquic.quic.crypto import CryptoPair

# The QUIC versions read: v1 (RFC 9000) and v2 (RFC 9369). A packet of any other version gives up.
VERSIONS = frozenset({0x00000001, 0x6B3343CF})
# Initial packets read before giving up: a ClientHello takes one, or two with a post-quantum key share.
MAX_INITIAL_PACKETS = 4
# CRYPTO stream bytes read, and bytes held, before giving up, which bounds what one connection can make the reader hold.
MAX_CRYPTO_BYTES = 8 * 1024

_LONG_HEADER = 0x80
# A TLS handshake message starts with its type (1 byte) and body length (3 bytes).
_HANDSHAKE_HEADER = 4
_CLIENT_HELLO = 0x01
# Frame types a client's Initial packets carry while its ClientHello is under way (RFC 9000 section 19).
_PADDING = 0x00
_PING = 0x01
_ACK = 0x02
_ACK_ECN = 0x03
_CRYPTO = 0x06
_NOT_PADDING = re.compile(rb"[^\x00]")


class QuicNameReader:
    """Reads one client QUIC connection's site name from the ClientHello in its first Initial packets.

    ``feed`` takes the QUIC bytes of each client datagram until ``done``; malformed, truncated, undecryptable or
    unexpected input gives up with no name. It never raises.
    """

    __slots__ = (
        "_done",
        "_hello",
        "_initials",
        "_keyed_by",
        "_keys",
        "_name",
        "_opened",
        "_pending",
        "_pending_bytes",
        "_rekeyed",
    )

    def __init__(self) -> None:
        self._name: str | None = None
        self._done = False
        self._keys: CryptoPair | None = None
        # The Destination Connection ID and version the keys were derived for.
        self._keyed_by: tuple[bytes, int] = (b"", 0)
        self._rekeyed = False
        self._opened = False
        self._initials = 0
        # The CRYPTO stream from offset 0 up to its first gap, and the data that arrived past that gap, every copy.
        self._hello = bytearray()
        self._pending: list[tuple[int, bytes]] = []
        self._pending_bytes = 0

    @property
    def name(self) -> str | None:
        """The site name, lower-cased with no trailing dot; None until read, and for good if the reader gave up."""
        return self._name

    @property
    def done(self) -> bool:
        """Whether the name was read or the reader gave up; ``feed`` does nothing from then on."""
        return self._done

    @property
    def opened(self) -> bool:
        """Whether an Initial packet it was fed decrypted. The first is tried under keys from its own Destination
        Connection ID, which a client's Initial packets carry only until its server answers (RFC 9001 section 5.2)."""
        return self._opened

    def feed(self, payload: bytes) -> None:
        """Read the QUIC packets of one client datagram: its bytes after the SOCKS5 UDP header."""
        if self._done:
            return
        try:
            self._read_datagram(payload)
        except ValueError:
            # aioquic's parse and decryption errors (BufferReadError, CryptoError) are ValueErrors.
            self._finish(None)

    def _read_datagram(self, data: bytes) -> None:
        # aioquic.buffer re-exports Buffer without naming it in __all__, which strict mypy does not follow.
        from aioquic.buffer import Buffer  # type: ignore[attr-defined]
        from aioquic.quic.packet import QuicPacketType, pull_quic_header

        if not data:
            self._finish(None)
            return
        buf = Buffer(data=data)
        while not buf.eof():
            start = buf.tell()
            if not data[start] & _LONG_HEADER:
                # Zeros after a packet pad the datagram (RFC 9000 section 14.1). Anything else is a short header,
                # sent only once the handshake is done, so the ClientHello went by unread.
                if not start or data.count(0, start) != len(data) - start:
                    self._finish(None)
                return
            header = pull_quic_header(buf)
            if header.version not in VERSIONS:
                self._finish(None)
                return
            end = start + header.packet_length
            if header.packet_type is QuicPacketType.INITIAL:
                self._read_initial(
                    data[start:end], buf.tell() - start, header.destination_cid, header.version
                )
                if self._done:
                    return
            elif header.packet_type is not QuicPacketType.ZERO_RTT:
                # A Handshake packet comes only after the server answered the whole ClientHello, and a client never
                # sends a Retry.
                self._finish(None)
                return
            buf.seek(end)

    def _read_initial(self, packet: bytes, number_offset: int, cid: bytes, version: int) -> None:
        self._initials += 1
        if self._keys is None:
            self._keys, self._keyed_by = _client_keys(cid, version), (cid, version)
        # A client numbers its Initial packets from 0 (RFC 9000 section 12.3), so expecting 0 recovers the full number
        # of each of the first few.
        try:
            _, payload, _ = self._keys.decrypt_packet(packet, number_offset, 0)
        except ValueError:
            # aioquic's CryptoError. A client that got a Retry starts over under the connection ID the server chose
            # (RFC 9001 section 5.2): keys for this packet's own ID are tried once.
            if self._rekeyed or self._keyed_by == (cid, version):
                raise
            self._rekeyed = True
            self._keys, self._keyed_by = _client_keys(cid, version), (cid, version)
            _, payload, _ = self._keys.decrypt_packet(packet, number_offset, 0)
        self._opened = True
        self._read_frames(payload)
        if not self._done and self._initials >= MAX_INITIAL_PACKETS:
            self._finish(None)

    def _read_frames(self, payload: bytes) -> None:
        from aioquic.buffer import Buffer  # type: ignore[attr-defined]

        buf = Buffer(data=payload)
        while not buf.eof() and not self._done:
            kind = buf.pull_uint_var()
            if kind == _PADDING:
                # Padding fills most of an Initial packet: the run is skipped at once rather than byte by byte.
                found = _NOT_PADDING.search(payload, buf.tell())
                buf.seek(found.start() if found else len(payload))
            elif kind == _CRYPTO:
                offset = buf.pull_uint_var()
                self._add_crypto(offset, buf.pull_bytes(buf.pull_uint_var()))
            elif kind in (_ACK, _ACK_ECN):
                _skip_ack(buf, ecn=kind == _ACK_ECN)
            elif kind != _PING:
                # CONNECTION_CLOSE, or a frame a client's Initial packet does not carry.
                self._finish(None)

    def _add_crypto(self, offset: int, data: bytes) -> None:
        if offset + len(data) > MAX_CRYPTO_BYTES:
            self._finish(None)
            return
        if offset > len(self._hello):
            # Past a gap: clients split the ClientHello over frames and packets and send them out of order.
            self._pending_bytes += len(data)
            if len(self._hello) + self._pending_bytes > MAX_CRYPTO_BYTES:
                self._finish(None)
                return
            heapq.heappush(self._pending, (offset, data))
            return
        self._extend(offset, data)
        while self._pending and self._pending[0][0] <= len(self._hello):
            offset, data = heapq.heappop(self._pending)
            self._pending_bytes -= len(data)
            self._extend(offset, data)
        self._check_hello()

    def _extend(self, offset: int, data: bytes) -> None:
        # Only the bytes past what the stream already holds: the first copy of a byte is the one kept.
        self._hello += data[len(self._hello) - offset :]

    def _check_hello(self) -> None:
        hello = self._hello
        if len(hello) < _HANDSHAKE_HEADER:
            return
        size = _HANDSHAKE_HEADER + int.from_bytes(hello[1:_HANDSHAKE_HEADER], "big")
        if hello[0] != _CLIENT_HELLO or size > MAX_CRYPTO_BYTES:
            self._finish(None)
        elif len(hello) >= size:
            # No server_name, or an IP literal in it, reads as None.
            self._finish(sni_from_client_hello(bytes(hello[:size])))

    def _finish(self, name: str | None) -> None:
        self._name = name
        self._done = True
        self._keys = None
        self._hello = bytearray()
        self._pending = []
        self._pending_bytes = 0


def opening_packet(data: bytes, start: int) -> tuple[bytes, bool] | None:
    """The Destination Connection ID of the QUIC packet at ``start`` in a client datagram, the first it carries, when it
    is a v1 or v2 Initial or 0-RTT packet, and whether it is an Initial; None for any other packet or a header cut short.

    A client sends those long-header packets while its handshake is under way, every one to the same ID until its server
    answers (RFC 9000 section 7.2).
    """
    if start >= len(data) or not data[start] & _LONG_HEADER:
        return None
    from aioquic.buffer import Buffer  # type: ignore[attr-defined]
    from aioquic.quic.packet import QuicPacketType, pull_quic_header

    buf = Buffer(data=data)
    buf.seek(start)
    try:
        header = pull_quic_header(buf)
    except ValueError:
        # aioquic's BufferReadError, or a header it cannot read.
        return None
    if header.version not in VERSIONS:
        return None
    if header.packet_type is QuicPacketType.INITIAL:
        return header.destination_cid, True
    if header.packet_type is QuicPacketType.ZERO_RTT:
        return header.destination_cid, False
    return None


def _client_keys(cid: bytes, version: int) -> CryptoPair:
    """Keys that open a client's Initial packets sent to ``cid``, as the server derives them."""
    from aioquic.quic.crypto import CryptoPair

    keys = CryptoPair()
    keys.setup_initial(cid, is_client=False, version=version)
    return keys


def _skip_ack(buf: Buffer, *, ecn: bool) -> None:
    """Move past an ACK frame's fields after its type (RFC 9000 section 19.3)."""
    buf.pull_uint_var()  # Largest Acknowledged
    buf.pull_uint_var()  # ACK Delay
    ranges = buf.pull_uint_var()
    buf.pull_uint_var()  # First ACK Range
    for _ in range(ranges):
        buf.pull_uint_var()  # Gap
        buf.pull_uint_var()  # ACK Range Length
    if ecn:
        buf.pull_uint_var()  # ECT0
        buf.pull_uint_var()  # ECT1
        buf.pull_uint_var()  # ECN-CE

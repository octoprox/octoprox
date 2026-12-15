# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The answer that refuses a client's QUIC connection at once: a server Initial packet carrying a CONNECTION_CLOSE with
CONNECTION_REFUSED, as a server refusing a connection sends (RFC 9000 sections 5.2.2 and 10.2.3).

Server Initial keys derive from the client's first Destination Connection ID as its own do (RFC 9001 section 5.2, RFC
9369 section 3.3 for QUIC v2), so the relay can refuse a connection no server saw, and the client falls back to TCP
instead of waiting out its handshake. aioquic builds and protects the packet and is imported on first use.
"""

from __future__ import annotations

import os

from api.core.quic_sni import VERSIONS

# What the client is told, for its own logs.
REASON = b"Blocked by the connector's domain blacklist"
# The length of the connection ID the refusal gives as the server's, which the client never sends to.
_SERVER_CID_LENGTH = 8
# Room the packet is built in: far more than it takes.
_BUILD_BYTES = 1200
_LONG_HEADER = 0x80


def refusal(payload: bytes) -> bytes | None:
    """The server Initial packet refusing the QUIC connection whose datagram ``payload`` (its bytes after the SOCKS5
    UDP header) starts with a client Initial packet; None for any other payload, and when the refusal would be larger
    than ``payload``, so it never amplifies what it answers (RFC 9000 section 8.1)."""
    # aioquic.buffer re-exports Buffer without naming it in __all__, which strict mypy does not follow.
    from aioquic.buffer import Buffer  # type: ignore[attr-defined]
    from aioquic.quic.crypto import CryptoPair
    from aioquic.quic.packet import QuicErrorCode, QuicFrameType, QuicPacketType, pull_quic_header
    from aioquic.quic.packet_builder import QuicPacketBuilder

    if not payload or not payload[0] & _LONG_HEADER:
        return None
    try:
        header = pull_quic_header(Buffer(data=payload))
    except ValueError:
        # aioquic's BufferReadError, or a header it cannot read.
        return None
    if header.version not in VERSIONS or header.packet_type is not QuicPacketType.INITIAL:
        return None
    keys = CryptoPair()
    keys.setup_initial(header.destination_cid, is_client=False, version=header.version)
    builder = QuicPacketBuilder(
        host_cid=os.urandom(_SERVER_CID_LENGTH),
        peer_cid=header.source_cid,
        version=header.version,
        is_client=False,
        max_datagram_size=_BUILD_BYTES,
    )
    builder.start_packet(QuicPacketType.INITIAL, keys)
    # Its type, error code, frame type and reason length take a byte each.
    frame = builder.start_frame(QuicFrameType.TRANSPORT_CLOSE, capacity=4 + len(REASON))
    frame.push_uint_var(QuicErrorCode.CONNECTION_REFUSED)
    # The frame type that caused the close: 0, none in particular (RFC 9000 section 19.19).
    frame.push_uint_var(QuicFrameType.PADDING)
    frame.push_uint_var(len(REASON))
    frame.push_bytes(REASON)
    (packet,), _ = builder.flush()
    return packet if len(packet) <= len(payload) else None

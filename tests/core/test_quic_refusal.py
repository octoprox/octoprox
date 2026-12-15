# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The QUIC refusal the relay answers a blacklisted connection with: real aioquic clients of QUIC v1 and v2 read it as
their server refusing the connection, and it is made for a client Initial packet only, never larger than it."""

import pytest
from aioquic.buffer import Buffer, encode_uint_var
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection, QuicConnectionState
from aioquic.quic.crypto import CryptoPair
from aioquic.quic.events import ConnectionTerminated
from aioquic.quic.packet import (
    QuicErrorCode,
    QuicFrameType,
    QuicPacketType,
    QuicProtocolVersion,
    encode_long_header_first_byte,
    pull_quic_header,
)

from api.core.quic_refusal import REASON, refusal

V1 = QuicProtocolVersion.VERSION_1
V2 = QuicProtocolVersion.VERSION_2
SERVER = ("192.0.2.1", 443)
CID = bytes(range(8))


def _client(version: int = V1) -> tuple[QuicConnection, bytes]:
    """A real aioquic client of QUIC ``version`` and the first datagram it sends, its first Initial packet."""
    connection = QuicConnection(
        configuration=QuicConfiguration(
            is_client=True,
            server_name="blocked.example",
            alpn_protocols=["h3"],
            supported_versions=[version],
        )
    )
    connection.connect(SERVER, now=0.0)
    first, _ = connection.datagrams_to_send(now=0.0)[0]
    return connection, first


def _packet(packet_type: QuicPacketType, size: int, version: int = V1) -> bytes:
    """A client long-header packet of ``size`` bytes whose protected part is zeros, with 8-byte connection IDs as
    aioquic's client uses."""
    header = bytes([encode_long_header_first_byte(version, packet_type, 1)]) + version.to_bytes(4)
    header += bytes([len(CID)]) + CID + bytes([len(CID)]) + CID
    if packet_type is QuicPacketType.INITIAL:
        header += encode_uint_var(0)
    # The Length field in two bytes, as clients write it.
    length = size - len(header) - 2
    return header + (0x4000 | length).to_bytes(2) + bytes(length)


@pytest.mark.parametrize("version", [V1, V2], ids=["v1", "v2"])
def test_a_client_reads_it_as_its_server_refusing_the_connection(version: int) -> None:
    client, first = _client(version)

    client.receive_datagram(refusal(first) or b"", SERVER, now=0.01)

    # It stops at once, sending nothing more, and reports the close once its draining period ends (RFC 9000 10.2.2).
    assert client._state is QuicConnectionState.DRAINING
    assert client.datagrams_to_send(now=0.01) == []
    timer = client.get_timer()
    assert timer is not None
    client.handle_timer(now=timer)
    assert client.next_event() == ConnectionTerminated(
        error_code=QuicErrorCode.CONNECTION_REFUSED,
        frame_type=QuicFrameType.PADDING,
        reason_phrase=REASON.decode(),
    )


@pytest.mark.parametrize("version", [V1, V2], ids=["v1", "v2"])
def test_a_server_initial_to_the_client_under_the_server_initial_keys(version: int) -> None:
    _, first = _client(version)
    sent = pull_quic_header(Buffer(data=first))

    packet = refusal(first)

    assert packet is not None
    buf = Buffer(data=packet)
    header = pull_quic_header(buf)
    assert (header.version, header.packet_type, header.token) == (
        version,
        QuicPacketType.INITIAL,
        b"",
    )
    assert header.destination_cid == sent.source_cid
    assert len(header.source_cid) == 8
    assert header.packet_length == len(packet)
    # The client opens it with the server's Initial keys for the Destination Connection ID it chose.
    keys = CryptoPair()
    keys.setup_initial(sent.destination_cid, is_client=True, version=version)
    _, payload, number = keys.decrypt_packet(packet, buf.tell(), 0)
    assert number == 0
    # One CONNECTION_CLOSE (0x1c): CONNECTION_REFUSED (0x02), frame type 0, the reason.
    assert payload == b"\x1c\x02\x00" + bytes([len(REASON)]) + REASON


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\x40" + bytes(1199),
        _packet(QuicPacketType.ZERO_RTT, 1200),
        _packet(QuicPacketType.HANDSHAKE, 1200),
        _packet(QuicPacketType.INITIAL, 1200)[:40],
        b"\xc0\x00\x00",
        _packet(QuicPacketType.INITIAL, 1200, version=0xFF00001D),
        b"\xc0"
        + bytes(4)
        + bytes([len(CID)])
        + CID
        + bytes([len(CID)])
        + CID
        + b"\x00\x00\x00\x01",
    ],
    ids=[
        "empty",
        "short header",
        "0-rtt",
        "handshake",
        "cut short",
        "garbled",
        "draft-29",
        "version negotiation",
    ],
)
def test_nothing_but_a_client_initial_of_v1_or_v2_is_answered(payload: bytes) -> None:
    assert refusal(payload) is None


def test_it_is_never_larger_than_what_it_answers() -> None:
    size = len(refusal(_client()[1]) or b"")

    assert refusal(_packet(QuicPacketType.INITIAL, size)) is not None
    assert refusal(_packet(QuicPacketType.INITIAL, size - 1)) is None

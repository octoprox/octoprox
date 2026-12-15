# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Reading a QUIC connection's site name from its client's Initial packets: real aioquic clients, ClientHellos split
and reordered over CRYPTO frames and packets, and every way the reader gives up."""

import random
from collections.abc import Callable

import pytest
from aioquic.buffer import encode_uint_var
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from aioquic.quic.crypto import CryptoPair
from aioquic.quic.packet import QuicPacketType, QuicProtocolVersion, encode_long_header_first_byte
from aioquic.tls import Group

from api.core.quic_sni import MAX_CRYPTO_BYTES, QuicNameReader, opening_packet

V1 = QuicProtocolVersion.VERSION_1
V2 = QuicProtocolVersion.VERSION_2
# RFC 9001 Appendix A's Destination Connection ID, and two more for a client that was sent a Retry.
CID = bytes.fromhex("8394c8f03e515708")
RETRY_CID = bytes.fromhex("f067a5502a4262b5")
OTHER_CID = bytes.fromhex("0102030405060708")
SOURCE_CID = bytes.fromhex("c0ffee00c0ffee00")
PING = b"\x01"


class _ClassicClient(QuicConnection):
    """An aioquic client offering only classic key shares, as clients without post-quantum key exchange do, so its
    ClientHello fits one Initial packet."""

    def _initialize(self, peer_cid: bytes) -> None:
        super()._initialize(peer_cid)
        self.tls._supported_groups = [Group.X25519, Group.SECP256R1]


def _client_datagrams(
    server_name: str | None, client: type[QuicConnection] = QuicConnection, **configuration: object
) -> list[bytes]:
    """The datagrams an aioquic client sends first: its Initial packets, with the ClientHello asking for ``server_name``."""
    configuration.setdefault("alpn_protocols", ["h3"])
    connection = client(
        configuration=QuicConfiguration(is_client=True, server_name=server_name, **configuration)
    )
    connection.connect(("192.0.2.1", 443), now=0.0)
    return [data for data, _ in connection.datagrams_to_send(now=0.0)]


def _hello(name: bytes | None = b"site.example", *, padding: int = 0) -> bytes:
    """A small TLS 1.3 ClientHello handshake message asking for ``name``, grown by a padding extension of ``padding`` bytes."""
    extensions = b""
    if name is not None:
        entry = b"\x00" + len(name).to_bytes(2) + name
        server_name = len(entry).to_bytes(2) + entry
        extensions += b"\x00\x00" + len(server_name).to_bytes(2) + server_name
    extensions += b"\x00\x2b\x00\x03\x02\x03\x04"
    if padding:
        extensions += b"\x00\x15" + padding.to_bytes(2) + bytes(padding)
    body = b"\x03\x03" + bytes(32) + b"\x00" + b"\x00\x02\x13\x01" + b"\x01\x00"
    body += len(extensions).to_bytes(2) + extensions
    return b"\x01" + len(body).to_bytes(3) + body


def _crypto(offset: int, data: bytes) -> bytes:
    """A CRYPTO frame carrying ``data`` at ``offset`` of the handshake stream."""
    return b"\x06" + encode_uint_var(offset) + encode_uint_var(len(data)) + data


def _long_header(packet_type: QuicPacketType, version: int, cid: bytes, length: int) -> bytes:
    """A client's long header up to its Length field (with the empty token an Initial carries), for 2-byte packet numbers."""
    header = bytes([encode_long_header_first_byte(version, packet_type, 1)]) + version.to_bytes(4)
    header += bytes([len(cid)]) + cid + bytes([len(SOURCE_CID)]) + SOURCE_CID
    if packet_type is QuicPacketType.INITIAL:
        header += encode_uint_var(0)
    return header + encode_uint_var(length)


def _initial(
    frames: bytes,
    *,
    number: int = 0,
    cid: bytes = CID,
    version: int = V1,
    keyed_by: bytes | None = None,
) -> bytes:
    """A client Initial packet to ``cid`` carrying ``frames``, protected as a client protects it with the keys for
    ``keyed_by``, else for ``cid``."""
    keys = CryptoPair()
    keys.setup_initial(keyed_by or cid, is_client=True, version=version)
    payload = frames.ljust(4, b"\x00")
    header = _long_header(
        QuicPacketType.INITIAL, version, cid, 2 + len(payload) + keys.aead_tag_size
    )
    return keys.encrypt_packet(header + number.to_bytes(2), payload, number)


def _opaque(packet_type: QuicPacketType, size: int = 64) -> bytes:
    """A long-header packet of ``packet_type`` whose protected body the reader cannot and need not open."""
    return _long_header(packet_type, V1, CID, size) + random.Random(size).randbytes(size)


def _read(*datagrams: bytes) -> QuicNameReader:
    reader = QuicNameReader()
    for datagram in datagrams:
        reader.feed(datagram)
    return reader


class TestRealClients:
    def test_a_one_packet_client_hello(self) -> None:
        datagrams = _client_datagrams("WWW.Example.com", _ClassicClient)
        assert len(datagrams) == 1

        reader = _read(datagrams[0])

        assert reader.done
        assert reader.name == "www.example.com"

    def test_a_post_quantum_client_hello_gives_the_name_after_its_second_packet(self) -> None:
        first, second = _client_datagrams("www.google.com.au")
        reader = _read(first)
        assert not reader.done
        assert reader.name is None

        reader.feed(second)

        assert reader.done
        assert reader.name == "www.google.com.au"

    def test_a_client_hello_grown_by_alpn_values_over_two_packets(self) -> None:
        alpn = [f"protocol-{index:04d}" for index in range(120)]
        first, second = _client_datagrams("alpn.example", _ClassicClient, alpn_protocols=alpn)
        reader = _read(first)
        assert not reader.done

        reader.feed(second)

        assert reader.name == "alpn.example"

    def test_quic_v2(self) -> None:
        datagrams = _client_datagrams("v2.example", supported_versions=[V2])
        assert datagrams[0][1:5] == V2.to_bytes(4)

        reader = _read(*datagrams)

        assert reader.done
        assert reader.name == "v2.example"

    @pytest.mark.parametrize("server_name", [None, "192.0.2.10"], ids=["no-name", "ip-address"])
    def test_a_client_hello_without_a_name(self, server_name: str | None) -> None:
        reader = _read(*_client_datagrams(server_name))

        assert reader.done
        assert reader.name is None


class TestCryptoFrames:
    def test_frames_split_reordered_and_repeated_in_one_packet(self) -> None:
        # As Chrome sends it: the ClientHello cut into frames, shuffled, with PING and PADDING between them.
        hello = _hello(b"chrome.example", padding=400)
        frames = [
            _crypto(300, hello[300:]),
            PING,
            _crypto(120, hello[120:300]),
            bytes(17),  # PADDING frames
            _crypto(0, hello[:60]),
            _crypto(40, hello[40:200]),
            PING,
            _crypto(60, hello[60:120]),
            _crypto(0, hello[:10]),
        ]

        reader = _read(_initial(b"".join(frames)))

        assert reader.name == "chrome.example"

    def test_frames_reordered_across_packets(self) -> None:
        hello = _hello(b"two.example", padding=1500)
        tail = _initial(_crypto(900, hello[900:]) + bytes(30), number=1)
        head = _initial(_crypto(0, hello[:900]), number=0)
        reader = _read(tail)
        assert not reader.done

        reader.feed(head)

        assert reader.name == "two.example"

    def test_ack_frames_are_skipped(self) -> None:
        # ACK: largest 5, delay 0, two more ranges; ACK_ECN: largest 3, one range, three ECN counts.
        ack = b"\x02\x05\x00\x02\x00" + b"\x01\x00" + b"\x00\x00"
        ack_ecn = b"\x03\x03\x00\x00\x00" + b"\x01\x02\x03"
        hello = _hello(b"acked.example")

        reader = _read(_initial(ack + ack_ecn + PING + _crypto(0, hello)))

        assert reader.name == "acked.example"

    @pytest.mark.parametrize(
        "frame",
        [b"\x1c\x00\x00\x00", b"\x08\x00\x01x", b"\x1e"],
        ids=["connection-close", "stream", "handshake-done"],
    )
    def test_a_frame_no_client_initial_carries_gives_up(self, frame: bytes) -> None:
        hello = _hello()

        reader = _read(_initial(_crypto(0, hello[:50]) + frame + _crypto(50, hello[50:])))

        assert reader.done
        assert reader.name is None

    def test_a_handshake_message_other_than_a_client_hello_gives_up(self) -> None:
        server_hello = b"\x02" + _hello()[1:]

        reader = _read(_initial(_crypto(0, server_hello[:10])))

        assert reader.done
        assert reader.name is None

    def test_an_ip_address_as_server_name_gives_up(self) -> None:
        reader = _read(_initial(_crypto(0, _hello(b"192.0.2.10"))))

        assert reader.done
        assert reader.name is None


class TestPackets:
    def test_coalesced_initials_in_one_datagram(self) -> None:
        hello = _hello(b"coalesced.example", padding=700)
        datagram = _initial(_crypto(0, hello[:500]), number=0) + _initial(
            _crypto(500, hello[500:]), number=1
        )

        reader = _read(datagram)

        assert reader.name == "coalesced.example"

    def test_zero_rtt_and_padding_after_initials_are_skipped(self) -> None:
        hello = _hello(b"early.example", padding=900)
        first = (
            _initial(_crypto(0, hello[:600]), number=0)
            + _opaque(QuicPacketType.ZERO_RTT)
            + bytes(200)
        )
        second = _initial(_crypto(600, hello[600:]), number=1) + _opaque(QuicPacketType.ZERO_RTT)
        reader = _read(first)
        assert not reader.done

        reader.feed(second)

        assert reader.name == "early.example"

    def test_quic_v2_packets_split_and_reordered(self) -> None:
        hello = _hello(b"v2.example", padding=900)
        tail = _initial(_crypto(700, hello[700:]), number=1, version=V2)
        head = _initial(PING + _crypto(0, hello[:700]), number=0, version=V2)

        reader = _read(tail, head)

        assert reader.name == "v2.example"

    def test_an_initial_under_the_connection_id_a_retry_gave(self) -> None:
        hello = _hello(b"retried.example", padding=900)
        first = _initial(_crypto(0, hello[:600]), number=0, cid=CID)
        second = _initial(_crypto(0, hello), number=1, cid=RETRY_CID)

        reader = _read(first, second)

        assert reader.name == "retried.example"

    def test_keys_for_a_third_connection_id_are_not_tried(self) -> None:
        hello = _hello(b"retried.example", padding=1500)
        first = _initial(_crypto(0, hello[:500]), number=0, cid=CID)
        second = _initial(_crypto(500, hello[500:1000]), number=1, cid=RETRY_CID)
        third = _initial(_crypto(1000, hello[1000:]), number=2, cid=OTHER_CID)

        reader = _read(first, second)
        assert not reader.done
        reader.feed(third)

        assert reader.done
        assert reader.name is None


def _real_first() -> bytes:
    return _client_datagrams("www.example.com", _ClassicClient)[0]


def _with_version(version: int) -> bytes:
    datagram = _real_first()
    return datagram[:1] + version.to_bytes(4) + datagram[5:]


def _tampered() -> bytes:
    datagram = bytearray(_real_first())
    datagram[100] ^= 0x01
    return bytes(datagram)


class TestGivingUp:
    @pytest.mark.parametrize(
        "datagram",
        [
            lambda: random.Random(1).randbytes(1200),
            lambda: b"\xc3" + random.Random(2).randbytes(1199),
            lambda: b"",
            lambda: bytes(1200),
            lambda: _real_first()[:200],
            lambda: b"\x41" + CID + random.Random(3).randbytes(1191),
            lambda: _initial(_crypto(0, _hello()), version=0xFF00001D),
            lambda: _with_version(0),
            lambda: _opaque(QuicPacketType.HANDSHAKE) + _initial(_crypto(0, _hello())),
            _tampered,
            lambda: _initial(_crypto(0, _hello(None))),
        ],
        ids=[
            "garbage",
            "garbage-long-header",
            "empty",
            "zeros",
            "truncated",
            "short-header-first",
            "unknown-version",
            "version-negotiation",
            "handshake-packet",
            "undecryptable",
            "no-server-name",
        ],
    )
    def test_unreadable_input(self, datagram: Callable[[], bytes]) -> None:
        reader = _read(datagram())

        assert reader.done
        assert reader.name is None

    def test_a_short_header_after_an_unfinished_client_hello(self) -> None:
        hello = _hello(padding=900)
        first = _initial(_crypto(0, hello[:500]))

        reader = _read(first, b"\x41" + CID + bytes(40))

        assert reader.done
        assert reader.name is None

    def test_every_truncation_of_a_real_initial(self) -> None:
        # The post-quantum client's first Initial packet fills its whole datagram.
        datagram = _client_datagrams("www.example.com")[0]
        for size in range(1, len(datagram), 37):
            reader = _read(datagram[:size])

            assert reader.done, size
            assert reader.name is None


class TestLimits:
    def test_a_client_hello_over_four_initials_is_read(self) -> None:
        hello = _hello(b"four.example", padding=3800)
        cuts = [0, 1000, 2000, 3000, len(hello)]
        packets = [
            _initial(_crypto(cuts[i], hello[cuts[i] : cuts[i + 1]]), number=i) for i in range(4)
        ]

        reader = _read(*packets)

        assert reader.name == "four.example"

    def test_gives_up_after_four_initials(self) -> None:
        hello = _hello(b"five.example", padding=4800)
        cuts = [0, 1000, 2000, 3000, 4000, len(hello)]
        packets = [
            _initial(_crypto(cuts[i], hello[cuts[i] : cuts[i + 1]]), number=i) for i in range(5)
        ]
        reader = _read(*packets[:3])
        assert not reader.done

        reader.feed(packets[3])
        assert reader.done
        reader.feed(packets[4])

        assert reader.name is None

    def test_gives_up_on_crypto_data_past_8_kib(self) -> None:
        reader = _read(_initial(_crypto(MAX_CRYPTO_BYTES - 100, bytes(101))))

        assert reader.done
        assert reader.name is None

    def test_gives_up_once_what_it_holds_past_a_gap_passes_8_kib(self) -> None:
        """Copies of a frame each count, so repeated or overlapping frames cannot make it hold more than the bound."""
        copy = _crypto(100, bytes(MAX_CRYPTO_BYTES // 2))

        assert not _read(_initial(copy * 2)).done
        reader = _read(_initial(copy * 3))

        assert reader.done
        assert reader.name is None

    def test_gives_up_on_a_client_hello_longer_than_8_kib(self) -> None:
        hello = _hello(b"huge.example", padding=MAX_CRYPTO_BYTES)

        reader = _read(_initial(_crypto(0, hello[:1000])))

        assert reader.done
        assert reader.name is None


class TestDone:
    def test_a_name_stays_once_read(self) -> None:
        reader = _read(_real_first())

        reader.feed(_initial(_crypto(0, _hello(b"other.example")), cid=OTHER_CID))
        reader.feed(random.Random(4).randbytes(1200))

        assert reader.done
        assert reader.name == "www.example.com"

    def test_giving_up_stays(self) -> None:
        reader = _read(b"\x41" + bytes(100))

        reader.feed(_real_first())

        assert reader.done
        assert reader.name is None


class TestOpened:
    """Whether an Initial packet opened under keys from its own ID: a client's do until its server answers, after which
    it sends to the server's ID under the keys of the ID it first sent to."""

    @pytest.mark.parametrize(
        "datagram",
        [_real_first, lambda: _initial(_crypto(0, _hello(None))), lambda: _initial(PING)],
        ids=["client-hello", "no-server-name", "no-client-hello"],
    )
    def test_a_client_initial_under_keys_from_its_own_id_opens(
        self, datagram: Callable[[], bytes]
    ) -> None:
        assert _read(datagram()).opened

    @pytest.mark.parametrize(
        "datagram",
        [
            lambda: _initial(PING, cid=OTHER_CID, keyed_by=CID),
            lambda: random.Random(5).randbytes(1200),
            lambda: b"",
            lambda: _opaque(QuicPacketType.HANDSHAKE),
            lambda: _initial(_crypto(0, _hello()), version=0xFF00001D),
        ],
        ids=["after-the-answer", "garbage", "empty", "handshake-packet", "unknown-version"],
    )
    def test_nothing_else_opens(self, datagram: Callable[[], bytes]) -> None:
        reader = _read(datagram())

        assert reader.done
        assert not reader.opened


class TestOpeningPacket:
    """The Destination Connection ID of the Initial or 0-RTT packet a client datagram starts with."""

    @pytest.mark.parametrize(
        ("packet", "initial"),
        [
            (lambda: _initial(PING), True),
            (lambda: _initial(PING, version=V2), True),
            (lambda: _opaque(QuicPacketType.ZERO_RTT), False),
            (lambda: _long_header(QuicPacketType.ZERO_RTT, V2, CID, 40) + bytes(40), False),
        ],
        ids=["initial", "v2-initial", "0-rtt", "v2-0-rtt"],
    )
    def test_an_initial_or_0_rtt_packet(self, packet: Callable[[], bytes], initial: bool) -> None:
        # After a SOCKS5 UDP header, as the relay reads it.
        assert opening_packet(bytes(10) + packet(), 10) == (CID, initial)

    @pytest.mark.parametrize(
        "datagram",
        [
            lambda: _opaque(QuicPacketType.HANDSHAKE),
            lambda: b"\x41" + CID + bytes(40),
            lambda: _initial(PING, version=0xFF00001D),
            lambda: _with_version(0),
            lambda: _initial(PING)[:20],
            lambda: b"",
            lambda: random.Random(6).randbytes(1200),
        ],
        ids=[
            "handshake",
            "short-header",
            "unknown-version",
            "version-negotiation",
            "cut-short",
            "empty",
            "garbage",
        ],
    )
    def test_any_other_packet(self, datagram: Callable[[], bytes]) -> None:
        assert opening_packet(bytes(10) + datagram(), 10) is None

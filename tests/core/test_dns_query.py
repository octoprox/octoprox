# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The DNS wire format the UDP relay asks a resolver with: an A query, and the IPv4 addresses read from its response."""

import socket
import struct

import pytest

from api.core.dns_query import a_answers, a_query

QUERY_ID = 0x1234
# www.google.com as a query's question carries it: the labels, the zero label, type A and class IN.
QUESTION = b"\x03www\x06google\x03com\x00\x00\x01\x00\x01"


def _response(
    query_id: int = QUERY_ID, flags: int = 0x8180, records: list[bytes] | None = None
) -> bytes:
    """A response to the query for www.google.com: its question, then ``records``, the answer section."""
    records = records or []
    return (
        struct.pack("!HHHHHH", query_id, flags, 1, len(records), 0, 0)
        + QUESTION
        + b"".join(records)
    )


def _record(kind: int, data: bytes, name: bytes = b"\xc0\x0c") -> bytes:
    """An answer record of type ``kind`` (class IN), its name a pointer to the question's by default."""
    return name + struct.pack("!HHIH", kind, 1, 300, len(data)) + data


def _a(address: str, name: bytes = b"\xc0\x0c") -> bytes:
    return _record(1, socket.inet_aton(address), name)


class TestQuery:
    def test_a_recursive_query_for_the_names_a_records(self) -> None:
        assert (
            a_query("www.google.com", QUERY_ID)
            == struct.pack("!HHHHHH", QUERY_ID, 0x0100, 1, 0, 0, 0) + QUESTION
        )

    def test_a_name_with_a_trailing_dot_asks_the_same(self) -> None:
        assert a_query("www.google.com.", QUERY_ID) == a_query("www.google.com", QUERY_ID)


class TestAnswers:
    def test_the_a_records_in_order_past_a_cname_and_its_target(self) -> None:
        cname_target = b"\x03www\x01l\xc0\x10"
        response = _response(
            records=[
                _record(5, cname_target),
                _a("142.250.70.100", b"\xc0\x2c"),
                _a("142.250.70.101", b"\x03www\x01l\x06google\x03com\x00"),
            ]
        )

        assert a_answers(response, QUERY_ID) == [
            socket.inet_aton("142.250.70.100"),
            socket.inet_aton("142.250.70.101"),
        ]

    def test_records_of_other_types_or_sizes_are_left_out(self) -> None:
        response = _response(records=[_record(28, bytes(16)), _record(1, bytes(5)), _a("8.8.8.8")])

        assert a_answers(response, QUERY_ID) == [socket.inet_aton("8.8.8.8")]

    @pytest.mark.parametrize("flags", [0x8183, 0x8182])
    def test_an_error_response_carries_no_address(self, flags: int) -> None:
        assert a_answers(_response(flags=flags, records=[_a("8.8.8.8")]), QUERY_ID) == []

    def test_a_response_to_another_query_is_not_one(self) -> None:
        assert (
            a_answers(_response(query_id=QUERY_ID + 1, records=[_a("8.8.8.8")]), QUERY_ID) is None
        )

    def test_a_query_is_not_a_response(self) -> None:
        assert a_answers(a_query("www.google.com", QUERY_ID), QUERY_ID) is None

    def test_a_response_cut_short_anywhere_is_not_one(self) -> None:
        response = _response(records=[_record(5, b"\x03www\x01l\xc0\x10"), _a("8.8.8.8")])

        assert all(a_answers(response[:cut], QUERY_ID) is None for cut in range(len(response)))

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The DNS wire format the UDP relay asks a resolver with: an A query, and the IPv4 addresses read from its response."""

import socket
import struct

import pytest

from api.core.dns_query import a_answers, a_query

QUERY_ID = 0x1234
NAME = "www.google.com"
# www.google.com as a query's question carries it: the labels, the zero label, type A and class IN.
QUESTION = b"\x03www\x06google\x03com\x00\x00\x01\x00\x01"
# Names other than the one asked, as an answer's records carry them.
ALIAS = b"\x01a\x07example\x00"
TARGET = b"\x01b\x07example\x00"
OTHER = b"\x05other\x07example\x00"


def _response(
    query_id: int = QUERY_ID,
    flags: int = 0x8180,
    records: list[bytes] | None = None,
    question: bytes = QUESTION,
) -> bytes:
    """A response to the query for www.google.com: ``question``, then ``records``, the answer section."""
    records = records or []
    return (
        struct.pack("!HHHHHH", query_id, flags, 1, len(records), 0, 0)
        + question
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
    def test_the_a_records_of_the_name_asked_in_any_case(self) -> None:
        response = _response(
            records=[_a("142.250.70.100"), _a("142.250.70.101", b"\x03WWW\x06Google\x03com\x00")]
        )

        assert a_answers(response, NAME, QUERY_ID) == [
            socket.inet_aton("142.250.70.100"),
            socket.inet_aton("142.250.70.101"),
        ]

    def test_a_question_repeated_in_another_case_is_the_one_asked(self) -> None:
        response = _response(
            question=b"\x03WWW\x06GOOGLE\x03COM\x00\x00\x01\x00\x01", records=[_a("8.8.8.8")]
        )

        assert a_answers(response, NAME, QUERY_ID) == [socket.inet_aton("8.8.8.8")]

    def test_the_a_records_in_order_past_a_cname_and_its_target(self) -> None:
        cname_target = b"\x03www\x01l\xc0\x10"
        response = _response(
            records=[
                _record(5, cname_target),
                _a("142.250.70.100", b"\xc0\x2c"),
                _a("142.250.70.101", b"\x03www\x01l\x06google\x03com\x00"),
            ]
        )

        assert a_answers(response, NAME, QUERY_ID) == [
            socket.inet_aton("142.250.70.100"),
            socket.inet_aton("142.250.70.101"),
        ]

    def test_the_a_records_at_the_end_of_a_chain_of_cnames_in_any_order(self) -> None:
        response = _response(
            records=[_a("142.250.70.100", TARGET), _record(5, TARGET, ALIAS), _record(5, ALIAS)]
        )

        assert a_answers(response, NAME, QUERY_ID) == [socket.inet_aton("142.250.70.100")]

    def test_a_records_of_another_name_or_of_its_alias_are_left_out(self) -> None:
        response = _response(
            records=[
                _a("6.6.6.6", OTHER),
                _record(5, TARGET, OTHER),
                _a("6.6.6.7", TARGET),
                _a("8.8.8.8"),
            ]
        )

        assert a_answers(response, NAME, QUERY_ID) == [socket.inet_aton("8.8.8.8")]

    def test_records_of_other_types_or_sizes_are_left_out(self) -> None:
        response = _response(records=[_record(28, bytes(16)), _record(1, bytes(5)), _a("8.8.8.8")])

        assert a_answers(response, NAME, QUERY_ID) == [socket.inet_aton("8.8.8.8")]

    @pytest.mark.parametrize("flags", [0x8183, 0x8182])
    def test_an_error_response_carries_no_address(self, flags: int) -> None:
        assert a_answers(_response(flags=flags, records=[_a("8.8.8.8")]), NAME, QUERY_ID) == []

    def test_a_response_to_another_query_is_not_one(self) -> None:
        response = _response(query_id=QUERY_ID + 1, records=[_a("8.8.8.8")])

        assert a_answers(response, NAME, QUERY_ID) is None

    @pytest.mark.parametrize(
        "question",
        [
            OTHER + b"\x00\x01\x00\x01",
            QUESTION[:-4] + b"\x00\x1c\x00\x01",
            QUESTION[:-2] + b"\x00\x03",
        ],
        ids=["another name", "type AAAA", "class CH"],
    )
    def test_a_response_to_another_question_is_not_one(self, question: bytes) -> None:
        response = _response(question=question, records=[_a("8.8.8.8")])

        assert a_answers(response, NAME, QUERY_ID) is None

    def test_a_query_is_not_a_response(self) -> None:
        assert a_answers(a_query(NAME, QUERY_ID), NAME, QUERY_ID) is None

    def test_a_response_cut_short_anywhere_is_not_one(self) -> None:
        response = _response(records=[_record(5, b"\x03www\x01l\xc0\x10"), _a("8.8.8.8")])

        assert all(
            a_answers(response[:cut], NAME, QUERY_ID) is None for cut in range(len(response))
        )

    def test_the_a_records_of_a_name_of_the_most_labels_named_by_a_pointer(self) -> None:
        name = ".".join(["a"] * 127)
        response = _response(question=a_query(name, QUERY_ID)[12:], records=[_a("8.8.8.8")])

        assert a_answers(response, name, QUERY_ID) == [socket.inet_aton("8.8.8.8")]

    def test_a_name_pointing_at_itself_is_not_one(self) -> None:
        # The first record starts past the 12-byte header and the 20-byte question, at offset 32.
        assert a_answers(_response(records=[_a("8.8.8.8", b"\xc0\x20")]), NAME, QUERY_ID) is None

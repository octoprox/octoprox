# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Just enough of the DNS wire format (RFC 1035) to ask a resolver for a name's IPv4 addresses and read its answer.

The UDP relay asks a public resolver through the vendor's relay, so the answer is the one near the exit.
"""

from __future__ import annotations

import struct

# Record type A and class IN.
_A = 1
_IN = 1
# Header flags: a response, recursion desired, and the response code's bits.
_RESPONSE = 0x8000
_RECURSION_DESIRED = 0x0100
_RCODE = 0x000F
_HEADER = struct.Struct("!HHHHHH")
_RECORD = struct.Struct("!HHIH")
# The two top bits of a length byte that make it a compression pointer instead (RFC 1035 section 4.1.4).
_POINTER = 0xC0


def a_query(name: str, query_id: int) -> bytes:
    """A recursive query for the A records of ``name``, a clean host name, under the ID ``query_id``."""
    labels = b"".join(
        bytes([len(label)]) + label for label in name.encode("ascii").split(b".") if label
    )
    return (
        _HEADER.pack(query_id, _RECURSION_DESIRED, 1, 0, 0, 0)
        + labels
        + b"\x00"
        + struct.pack("!HH", _A, _IN)
    )


def a_answers(message: bytes, query_id: int) -> list[bytes] | None:
    """The IPv4 addresses, four bytes each and in order, in a response to the query ``query_id``: none for an error
    response. None when ``message`` is not a whole response to that query."""
    try:
        answer_id, flags, questions, answers, _, _ = _HEADER.unpack_from(message)
        if answer_id != query_id or not flags & _RESPONSE:
            return None
        if flags & _RCODE:
            return []
        offset = _HEADER.size
        for _ in range(questions):
            offset = _past_name(message, offset) + 4
        found: list[bytes] = []
        for _ in range(answers):
            offset = _past_name(message, offset)
            kind, klass, _, size = _RECORD.unpack_from(message, offset)
            offset += _RECORD.size
            if offset + size > len(message):
                return None
            if kind == _A and klass == _IN and size == 4:
                found.append(message[offset : offset + 4])
            offset += size
    except (struct.error, IndexError):
        return None
    return found


def _past_name(message: bytes, offset: int) -> int:
    """Where the name at ``offset`` ends: past its zero label, or past the pointer that ends it.

    Raises:
        IndexError: the message ends inside the name.
    """
    while True:
        length = message[offset]
        if length & _POINTER == _POINTER:
            if offset + 1 >= len(message):
                raise IndexError("DNS name pointer cut short")
            return offset + 2
        if not length:
            return offset + 1
        offset += 1 + length

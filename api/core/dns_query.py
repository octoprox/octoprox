# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Just enough of the DNS wire format (RFC 1035) to ask a resolver for a name's IPv4 addresses and read its answer.

The UDP relay asks a public resolver through the vendor's relay, so the answer is the one near the exit. An answer
counts only when it repeats the question asked, and only the addresses of the name asked and of its aliases are taken.
"""

from __future__ import annotations

import struct

# Record types A and CNAME, and class IN.
_A = 1
_CNAME = 5
_IN = 1
# Header flags: a response, recursion desired, and the response code's bits.
_RESPONSE = 0x8000
_RECURSION_DESIRED = 0x0100
_RCODE = 0x000F
_HEADER = struct.Struct("!HHHHHH")
_QUESTION = struct.Struct("!HH")
_RECORD = struct.Struct("!HHIH")
# The two top bits of a length byte that make it a compression pointer instead (RFC 1035 section 4.1.4).
_POINTER = 0xC0
# The labels and pointers read for one name before it counts as a loop of pointers: a name has at most 127 labels and
# its zero label, and a pointer can lead to each of them.
_NAME_STEPS = 256
# The CNAME records followed from the name asked: a resolver's answer carries a few at most.
_ALIASES = 8

# A name as its labels, in lower case.
type _Name = tuple[bytes, ...]


def a_query(name: str, query_id: int) -> bytes:
    """A recursive query for the A records of ``name``, a clean host name, under the ID ``query_id``."""
    labels = b"".join(bytes([len(label)]) + label for label in _labels(name))
    return (
        _HEADER.pack(query_id, _RECURSION_DESIRED, 1, 0, 0, 0)
        + labels
        + b"\x00"
        + _QUESTION.pack(_A, _IN)
    )


def a_answers(message: bytes, name: str, query_id: int) -> list[bytes] | None:
    """The IPv4 addresses of ``name``, four bytes each and in order, in a response to the query ``query_id`` for its A
    records: those of the name and of the aliases its CNAME records lead to, none for an error response. None when
    ``message`` is not a whole response to that query."""
    try:
        answer_id, flags, questions, answers, _, _ = _HEADER.unpack_from(message)
        if answer_id != query_id or not flags & _RESPONSE or questions != 1:
            return None
        asked, offset = _name(message, _HEADER.size)
        if asked != tuple(_labels(name.lower())):
            return None
        if _QUESTION.unpack_from(message, offset) != (_A, _IN):
            return None
        if flags & _RCODE:
            return []
        offset += _QUESTION.size
        aliases: dict[_Name, _Name] = {}
        found: list[tuple[_Name, bytes]] = []
        for _ in range(answers):
            owner, offset = _name(message, offset)
            kind, klass, _, size = _RECORD.unpack_from(message, offset)
            offset += _RECORD.size
            if offset + size > len(message):
                return None
            if kind == _A and klass == _IN and size == 4:
                found.append((owner, message[offset : offset + 4]))
            elif kind == _CNAME and klass == _IN:
                aliases[owner] = _name(message, offset)[0]
            offset += size
    except (struct.error, IndexError):
        return None
    owners = [asked]
    while len(owners) <= _ALIASES and owners[-1] in aliases:
        owners.append(aliases[owners[-1]])
    return [address for owner, address in found if owner in owners]


def _labels(name: str) -> list[bytes]:
    """The labels of ``name``, a clean host name, without the empty one a trailing dot leaves."""
    return [label for label in name.encode("ascii").split(b".") if label]


def _name(message: bytes, offset: int) -> tuple[_Name, int]:
    """The labels of the name at ``offset``, in lower case, and where it ends in place: past its zero label, or past
    the first pointer it follows.

    Raises:
        IndexError: the message ends inside the name, or the name runs past ``_NAME_STEPS`` labels and pointers.
    """
    labels: list[bytes] = []
    end = 0
    for _ in range(_NAME_STEPS):
        length = message[offset]
        if length & _POINTER == _POINTER:
            end = end or offset + 2
            offset = (length & ~_POINTER) << 8 | message[offset + 1]
        elif length:
            labels.append(message[offset + 1 : offset + 1 + length].lower())
            offset += 1 + length
        else:
            return tuple(labels), end or offset + 1
    raise IndexError("DNS name too long, or a loop of pointers")

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""What echo origins advertised for HTTP/3 in ``Alt-Svc`` (RFC 7838), remembered per process.

A gateway learns from every echo answer it reads and checks an exit over HTTP/3 only while the echo's origin has a
live ``h3`` alternative. Each header replaces what its origin advertised before, ``clear`` included, and an
alternative lasts its ``ma`` seconds, 24 hours when the header names none. Only https origins are kept: HTTP/3 runs
over TLS. A changed echo URL is another origin, so nothing needs forgetting when it changes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from api.core.socks5 import encode_address

# How long an alternative lasts when its header gives no ``ma`` (RFC 7838 section 3.1), in seconds.
DEFAULT_MAX_AGE = 24 * 3600.0
# The only protocol remembered: HTTP/3 over QUIC version 1 (RFC 9114).
H3 = "h3"
# A quoted string's escaped character (RFC 9110 section 5.6.4).
_QUOTED_PAIR = re.compile(r"\\(.)")
# A port, or a max-age's delta-seconds: ASCII digits only.
_DIGITS = re.compile(r"[0-9]+")


@dataclass(frozen=True)
class _Alternative:
    """An origin's ``h3`` alternative: where to reach it, and until when (the caller's clock)."""

    host: str
    port: int
    expires_at: float


class AltSvcMemory:
    """The ``h3`` alternative each https echo origin last advertised, until its max-age runs out."""

    def __init__(self) -> None:
        self._alternatives: dict[str, _Alternative] = {}

    def learn(self, url: str, header: str | None, now: float) -> None:
        """Take in the ``Alt-Svc`` of an answer from ``url`` at ``now``; an answer without one changes nothing.

        The header replaces what the origin advertised before: ``clear``, or a header with no usable ``h3``
        alternative, forgets it.
        """
        origin = _origin(url)
        if origin is None or header is None or not header.strip():
            return
        alternative = _h3_alternative(header, origin[1], now)
        if alternative is None:
            self._alternatives.pop(origin[0], None)
        else:
            self._alternatives[origin[0]] = alternative

    def h3_authority(self, url: str, now: float) -> tuple[str, int] | None:
        """The host and UDP port ``url``'s origin speaks HTTP/3 at, or None when it advertised none still live at ``now``."""
        origin = _origin(url)
        if origin is None:
            return None
        alternative = self._alternatives.get(origin[0])
        if alternative is None:
            return None
        if now >= alternative.expires_at:
            del self._alternatives[origin[0]]
            return None
        return alternative.host, alternative.port


def _origin(url: str) -> tuple[str, str] | None:
    """The memory's key for ``url``, its https origin, and the origin's host; None for any other scheme or no host."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port or 443
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or not parts.hostname:
        return None
    host = parts.hostname.lower()
    return f"https://{host}:{port}", host


def _h3_alternative(header: str, origin_host: str, now: float) -> _Alternative | None:
    """The first ``h3`` alternative of an ``Alt-Svc`` value that names a valid authority, or None (``clear`` included)."""
    if header.strip() == "clear":
        return None
    for value in _split(header, ","):
        alternative, *parameters = _split(value, ";")
        protocol, _, authority = alternative.partition("=")
        if protocol.strip() != H3:
            continue
        endpoint = _authority(_unquote(authority), origin_host)
        if endpoint is None:
            continue
        max_age = DEFAULT_MAX_AGE
        for parameter in parameters:
            name, _, raw = parameter.partition("=")
            if name.strip().lower() == "ma" and _DIGITS.fullmatch(seconds := _unquote(raw)):
                max_age = float(seconds)
        return _Alternative(endpoint[0], endpoint[1], now + max_age)
    return None


def _authority(text: str, origin_host: str) -> tuple[str, int] | None:
    """The host and port of an alt-authority, ``[host]:port``; an empty host is the origin's. None for a host a SOCKS5
    header cannot name (an empty or overlong label), which the check through a vendor's relay could not reach."""
    host, colon, port = text.rpartition(":")
    if not colon or not _DIGITS.fullmatch(port) or not 1 <= int(port) <= 65535:
        return None
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    host = host.lower() or origin_host
    try:
        encode_address(host, int(port))
    except ValueError:
        return None
    return host, int(port)


def _split(text: str, separator: str) -> list[str]:
    """``text`` split at each ``separator`` outside a quoted string."""
    parts: list[str] = []
    current: list[str] = []
    quoted = escaped = False
    for char in text:
        if escaped:
            escaped = False
        elif quoted and char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == separator and not quoted:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    return parts


def _unquote(text: str) -> str:
    """A token or quoted string's value."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        return _QUOTED_PAIR.sub(r"\1", text[1:-1])
    return text

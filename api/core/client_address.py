# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The address a request came from: the peer, or behind a trusted balancer the address it saw connect.

Behind a load balancer the peer is the balancer, so the client IP is read from ``X-Forwarded-For`` only when the peer
is in the trusted networks (``geo.echo.trusted_proxies``).
"""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING

from api.geo.readers import is_ip

if TYPE_CHECKING:
    from starlette.datastructures import Headers


def parse_trusted(cidrs: list[str]) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in cidrs:
        text = raw.strip()
        if not text:
            continue
        try:
            networks.append(ipaddress.ip_network(text, strict=False))
        except ValueError:
            continue
    return networks


def forwarded_for_of(headers: Headers) -> str | None:
    """Every ``X-Forwarded-For`` line of a request joined in order, or None when there is none.

    A balancer may add a line of its own rather than append to the client's,
    as HAProxy does, so the first line alone can be the client's forgery.
    """
    return ", ".join(headers.getlist("x-forwarded-for")) or None


def client_ip(
    peer: str | None,
    forwarded_for: str | None,
    trusted: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> str | None:
    """A client's address: the peer, or the address a trusted balancer saw connect.

    ``X-Forwarded-For`` is appended to by every hop, so its rightmost entry
    not belonging to a trusted network is the address that connected to the
    balancer: for the echo the proxy's exit, for a sign-in the person's
    browser. Anything to the left was written by the client itself and must
    not be trusted.
    """
    if not peer or not is_ip(peer):
        return None
    if not forwarded_for or not trusted:
        return peer
    try:
        peer_address = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if not any(peer_address in network for network in trusted):
        return peer
    for hop in reversed(forwarded_for.split(",")):
        candidate = hop.strip()
        if not is_ip(candidate):
            continue
        if any(ipaddress.ip_address(candidate) in network for network in trusted):
            continue
        return candidate
    return peer

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""PROXY protocol on the proxy port end to end: a gateway behind a TCP front end that sends each client's address, as
the bundled cluster's nginx does, with UDP sent straight to the gateway's relay.

On one process of role ``all`` and on one process per role, with ``proxy_protocol_enabled`` on and the relay on: an
association takes datagrams from the address the front end's header named, so a front end claiming the client's own
address gives a round trip and one claiming another address has every datagram dropped as ``source``. HTTP and SOCKS5
CONNECT pass through the front end, and a client that skips it is closed.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest

from api.core.socks5 import Rep
from tests.e2e.fakes import (
    LOOPBACK,
    FakeSocksUpstream,
    FakeTarget,
    FakeUdpTarget,
    FakeUpstream,
    ProxyProtocolFront,
)
from tests.e2e.harness import (
    SLACK_SECONDS,
    Cluster,
    Process,
    Roles,
    UdpClient,
    create_session_pool,
    fetch,
    fetch_in_tunnel,
    socks_fetch_in_tunnel,
    start_all_in_one,
    start_split,
    until,
)

pytestmark = pytest.mark.e2e

# Starts a layout of processes with settings overrides: returns where the admin writes and the client connects.
type Layout = Callable[..., Awaitable[Roles]]
LAYOUTS = pytest.mark.parametrize("start", [start_all_in_one, start_split], ids=["all", "split"])

# Every process: the fake vendor is on loopback, and the gateways take only connections that open with a header and
# run the UDP relay, which is off unless turned on.
BEHIND_FRONT_END = {
    "provider_egress_allow_private": True,
    "proxy_protocol_enabled": True,
    "udp_relay_enabled": True,
}
# What the vendor session username takes on the vendor's SOCKS5 port, for UDP only.
UDP_SUFFIX = "-udp-true"
# An address a front end claims that no datagram here comes from (TEST-NET-1, RFC 5737), so no second loopback
# address is needed: macOS has only 127.0.0.1 on lo0.
ELSEWHERE = "192.0.2.7"


@pytest.fixture
async def front(cluster: Cluster) -> AsyncIterator[Callable[..., Awaitable[ProxyProtocolFront]]]:
    """Starts a front end before a gateway's proxy port, claiming the address given; each stops before the cluster."""
    fronts: list[ProxyProtocolFront] = []

    async def start(gateway: Process, client: str = LOOPBACK) -> ProxyProtocolFront:
        server = ProxyProtocolFront(gateway.gateway.proxy_server.port, client)
        await server.start()
        fronts.append(server)
        return server

    yield start
    for server in fronts:
        await server.stop()


@LAYOUTS
async def test_an_association_takes_datagrams_from_the_address_the_header_named(
    cluster: Cluster,
    front: Callable[..., Awaitable[ProxyProtocolFront]],
    start: Layout,
    upstream: FakeUpstream,
    socks_upstream: FakeSocksUpstream,
    quic_site: tuple[str, int],
) -> None:
    roles = await start(cluster, **BEHIND_FRONT_END)
    pool = await create_session_pool(
        roles,
        upstream.account,
        port=upstream.port,
        udp={"port": socks_upstream.port, "username_suffix": UDP_SUFFIX},
    )

    # The control connection through the front end, its datagrams straight to the relay: a round trip.
    through = await front(roles.gateway)
    client = await UdpClient.associate(
        roles.gateway, pool, username=pool.with_params(sessid="9001"), via=through.address
    )
    client.send(quic_site, b"quic initial")
    _, answer = await client.receive()
    await client.close()
    assert FakeUdpTarget.read(answer)[1] == b"quic initial"

    # A front end claiming another client: the association is granted, and every datagram from here is dropped.
    elsewhere = await front(roles.gateway, ELSEWHERE)
    other = await UdpClient.associate(
        roles.gateway, pool, username=pool.with_params(sessid="9002"), via=elsewhere.address
    )
    other.send(quic_site, b"not from the client")
    await until(
        lambda: roles.gateway.gateway.snapshot().udp_dropped.get("source") == 1,
        within=SLACK_SECONDS,
        what="the datagram dropped as source",
    )
    await other.close()
    assert [datagram.payload for datagram in socks_upstream.datagrams] == [b"quic initial"]


@LAYOUTS
async def test_http_and_socks5_connect_pass_through_the_front_end_and_a_client_skipping_it_is_closed(
    cluster: Cluster,
    front: Callable[..., Awaitable[ProxyProtocolFront]],
    start: Layout,
    upstream: FakeUpstream,
    target: FakeTarget,
) -> None:
    roles = await start(cluster, **BEHIND_FRONT_END)
    pool = await create_session_pool(roles, upstream.account, port=upstream.port)
    through = await front(roles.gateway)

    response = await fetch(roles.gateway, pool, target.url("/e2e/http"), via=through.address)
    rep, body = await socks_fetch_in_tunnel(
        roles.gateway, pool, target, "/e2e/socks", via=through.address
    )
    skipped, _ = await fetch_in_tunnel(roles.gateway, pool, target, "/e2e/direct")

    assert response.status_code == 200 and response.json()["method"] == "GET"
    assert rep == Rep.SUCCEEDED and json.loads(body) == {"method": "GET", "path": "/e2e/socks"}
    # No header: closed with nothing answered, and the site never asked.
    assert skipped == b""
    assert all(not path.endswith("/e2e/direct") for path in target.paths)

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""HTTP/3 through Octoprox end to end: SOCKS5 UDP ASSOCIATE on the gateway's proxy port, relayed through the vendor's.

On one process of role ``all`` and on one process per role, a dynamic-sessions connector given a UDP setting through the
api takes a client's association: the gateway associates with the vendor's SOCKS5 port in the session's own vendor
session, relays datagrams both ways unchanged, and counts the association as one request. A vendor refusal reaches the
Failures page, a traffic cap ends a running association, a SOCKS5 CONNECT shares the port with HTTP, with location
preflight on an association is checked through a TCP echo in its vendor session first, and a gateway whose relay is off
answers an association as not supported.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.core import socks5
from api.core.socks5 import Command, Rep
from api.core.traffic_limiter import PROGRESS_REPORT_SECONDS
from api.core.udp_relay import SWEEP_SECONDS
from api.gateway.metering import METERING_INTERVAL_SECONDS
from api.models.connector import DEFAULT_TRAFFIC_LIMIT_STATUS
from api.models.proxy import ProxyProtocol
from tests.e2e.conftest import VENDOR_USERNAME
from tests.e2e.fakes import (
    ECHO_PATH,
    LOOPBACK,
    CarriedDatagram,
    FakeSocksUpstream,
    FakeTarget,
    FakeUdpTarget,
    FakeUpstream,
)
from tests.e2e.harness import (
    SLACK_SECONDS,
    Cluster,
    Pool,
    Roles,
    UdpClient,
    create_session_pool,
    failure_examples,
    fetch_in_tunnel,
    refused_association,
    socks_fetch_in_tunnel,
    start_all_in_one,
    start_split,
    totals_after,
    until,
)

pytestmark = pytest.mark.e2e

# Starts a layout of processes with settings overrides: returns where the admin writes and the client connects.
type Layout = Callable[..., Awaitable[Roles]]
LAYOUTS = pytest.mark.parametrize("start", [start_all_in_one, start_split], ids=["all", "split"])

# Every process of these tests: the fake vendor is on loopback, which a descriptor names only where private vendor
# addresses are allowed, and the gateways run the UDP relay, which is off unless turned on.
LOOPBACK_VENDOR = {"provider_egress_allow_private": True, "udp_relay_enabled": True}
# What the vendor session username takes on the vendor's SOCKS5 port, for UDP only.
UDP_SUFFIX = "-udp-true"
# The connector's traffic limit in the cap test, and the datagrams a client sends there: their payloads alone, both
# ways, take the connector past it.
LIMIT_BYTES = 32 * 1024
CAP_DATAGRAMS = 40
CAP_PAYLOAD = bytes(1000)
# The traffic limit in the cap test: it also cuts the transfers still running.
CAP_TRAFFIC_CONFIG: dict[str, Any] = {
    "limit_bytes": LIMIT_BYTES,
    "action": "interrupt",
    "period": "day",
}
# The metrics flush an hour apart in the cap test, as in test_traffic_limit, so every traffic decision reads the
# connector's bytes in the live window.
QUIET_FLUSH = {**LOOPBACK_VENDOR, "metrics_flush_interval": 3600}
# How long the block may take to reach the gateway once the datagrams are relayed: the association hands its counts to
# its meter at the next sweep, the meter reports them once its report period has passed, the gateway's metering
# writes its window to Redis on its cadence, and the decision, its runtime entry and the feed land within seconds.
BLOCKED_WITHIN_SECONDS = (
    SWEEP_SECONDS + PROGRESS_REPORT_SECONDS + METERING_INTERVAL_SECONDS + 3.0 + SLACK_SECONDS
)
# How long a running association may take to end once the gateway holds its connector back: the next sweep's flush.
ENDED_WITHIN_SECONDS = SWEEP_SECONDS + SLACK_SECONDS
# How long the vendor's association may take to end once the client's has: the gateway closes it at once.
VENDOR_ENDED_WITHIN_SECONDS = SLACK_SECONDS


async def udp_pool(
    roles: Roles, upstream: FakeUpstream, socks_upstream: FakeSocksUpstream, **fields: Any
) -> Pool:
    """A dynamic-sessions connector whose TCP goes to the vendor's HTTP proxies and whose HTTP/3 switch is on, its UDP
    going to the SOCKS5 port and suffix in the vendor's descriptor YAML; ``fields`` adds ``project`` or connector fields."""
    return await create_session_pool(
        roles,
        upstream.account,
        port=upstream.port,
        udp={"port": socks_upstream.port, "username_suffix": UDP_SUFFIX},
        **fields,
    )


@LAYOUTS
async def test_an_association_relays_datagrams_through_the_vendor_and_its_bytes_reach_the_totals(
    cluster: Cluster,
    start: Layout,
    upstream: FakeUpstream,
    socks_upstream: FakeSocksUpstream,
    udp_target: FakeUdpTarget,
    quic_site: tuple[str, int],
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    roles = await start(cluster, **LOOPBACK_VENDOR)
    pool = await udp_pool(roles, upstream, socks_upstream)

    client = await UdpClient.associate(
        roles.gateway, pool, username=pool.with_params(sessid="1001")
    )
    # The reply names the gateway's own address and a UDP port of its relay.
    assert client.relay[0] == LOOPBACK and client.relay[1] > 0
    client.send(quic_site, b"quic initial")
    header, answer = await client.receive()

    # Back unchanged under the header the site was named with; the site saw the vendor's exit, never the gateway.
    assert (header.host, header.port) == quic_site
    seen_from, echoed = FakeUdpTarget.read(answer)
    assert echoed == b"quic initial"
    ((received, source),) = udp_target.received
    assert received == b"quic initial" and seen_from == socks5.host_port(*source)
    # The vendor associated in a vendor session of the account, the UDP suffix added, and carried the datagram as sent.
    (association,) = socks_upstream.associations
    assert association.username.startswith(
        f"{VENDOR_USERNAME}-session-"
    ) and association.username.endswith(UDP_SUFFIX)
    assert socks_upstream.datagrams == [
        CarriedDatagram(association.username, socks5.host_port(*quic_site), b"quic initial")
    ]

    # The client closing its control connection ends the vendor's association too.
    await client.close()
    await until(
        association.ended.is_set,
        within=VENDOR_ENDED_WITHIN_SECONDS,
        what="the vendor's association ended",
    )
    # One request, its QUIC payload bytes both ways, after the SOCKS5 headers.
    totals = await totals_after(db_session_factory, pool.project_id, 1)
    assert (totals.request_count, totals.success_count, totals.failure_count) == (1, 1, 0)
    assert (totals.bytes_sent, totals.bytes_received) == (len(b"quic initial"), len(answer))


@LAYOUTS
async def test_a_sessions_tcp_and_udp_reach_the_vendor_in_one_vendor_session(
    cluster: Cluster,
    start: Layout,
    upstream: FakeUpstream,
    socks_upstream: FakeSocksUpstream,
    target: FakeTarget,
    quic_site: tuple[str, int],
) -> None:
    roles = await start(cluster, **LOOPBACK_VENDOR)
    pool = await udp_pool(roles, upstream, socks_upstream)
    session = pool.with_params(sessid="2002")

    status_line, tunnelled = await fetch_in_tunnel(
        roles.gateway, pool, target, "/e2e/tcp", username=session
    )
    assert status_line == b"HTTP/1.1 200 Connection Established"
    assert json.loads(tunnelled) == {"method": "GET", "path": "/e2e/tcp"}
    client = await UdpClient.associate(roles.gateway, pool, username=session)
    client.send(quic_site, b"h3")
    await client.receive()
    await client.close()
    other = await UdpClient.associate(roles.gateway, pool, username=pool.with_params(sessid="2003"))
    await other.close()

    # The CONNECT on the vendor's HTTP proxy and the ASSOCIATE on its SOCKS5 port name one vendor session, so one exit;
    # another client session is another vendor session.
    (connect,) = [request for request in upstream.carried if request.method == "CONNECT"]
    assert connect.username is not None and connect.username.startswith(
        f"{VENDOR_USERNAME}-session-"
    )
    first, second = socks_upstream.associations
    assert first.username == f"{connect.username}{UDP_SUFFIX}"
    assert second.username != first.username and second.username.endswith(UDP_SUFFIX)


@LAYOUTS
async def test_a_vendor_refusing_the_association_is_answered_with_its_code_and_shown_on_the_failures_page(
    cluster: Cluster,
    start: Layout,
    upstream: FakeUpstream,
    socks_upstream: FakeSocksUpstream,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    roles = await start(cluster, **LOOPBACK_VENDOR)
    pool = await udp_pool(roles, upstream, socks_upstream)
    socks_upstream.refusal = Rep.CONNECTION_REFUSED

    rep = await refused_association(roles.gateway, pool, username=pool.with_params(sessid="3003"))

    # The vendor's own code reaches the client; the vendor was asked in the session's vendor session.
    assert rep == Rep.CONNECTION_REFUSED
    (request,) = socks_upstream.requests
    assert request.command == Command.UDP_ASSOCIATE and request.username.endswith(UDP_SUFFIX)
    (record,) = await failure_examples(roles.api, pool.project_id, "upstream_rejected")
    assert (record["method"], record["target"], record["session_id"], record["status"]) == (
        "UDP ASSOCIATE",
        "udp",
        "3003",
        502,
    )
    assert (record["connector_id"], record["proxy_id"], record["upstream_status"]) == (
        pool.connector_id,
        pool.proxy_id,
        None,
    )
    assert "Connection refused by destination host" in record["message"]
    # A failed request of the connector, as a refused CONNECT is.
    totals = await totals_after(db_session_factory, pool.project_id, 1)
    assert (totals.request_count, totals.success_count, totals.failure_count) == (1, 0, 1)


@LAYOUTS
async def test_a_traffic_cap_ends_a_running_association(
    cluster: Cluster,
    start: Layout,
    upstream: FakeUpstream,
    socks_upstream: FakeSocksUpstream,
    quic_site: tuple[str, int],
) -> None:
    roles = await start(cluster, **QUIET_FLUSH)
    pool = await udp_pool(roles, upstream, socks_upstream, traffic_config=CAP_TRAFFIC_CONFIG)
    session = pool.with_params(sessid="4004")
    client = await UdpClient.associate(roles.gateway, pool, username=session)
    for _ in range(CAP_DATAGRAMS):
        client.send(quic_site, CAP_PAYLOAD)
        await client.receive()

    await until(
        lambda: roles.gateway.is_traffic_blocked(pool.connector_id),
        within=BLOCKED_WITHIN_SECONDS,
        what="the block on the gateway",
    )
    # The next sweep ends the association: the client sees its control connection close, and so does the vendor.
    await client.until_ended(within=ENDED_WITHIN_SECONDS)
    (association,) = socks_upstream.associations
    await until(
        association.ended.is_set,
        within=VENDOR_ENDED_WITHIN_SECONDS,
        what="the vendor's association ended",
    )
    # A new association is refused while the connector is held back, and asks the vendor nothing.
    assert await refused_association(roles.gateway, pool, username=session) == Rep.NOT_ALLOWED
    assert len(socks_upstream.requests) == 1

    # Both are logged as the cap, with the connector's status.
    records = await failure_examples(roles.api, pool.project_id, "traffic_limit_exceeded", count=2)
    assert {(record["method"], record["status"]) for record in records} == {
        ("UDP ASSOCIATE", DEFAULT_TRAFFIC_LIMIT_STATUS)
    }
    assert {record["message"] for record in records} == {
        "The connector serving this association has reached its traffic limit.",
        "Every connector that could serve this request has reached its traffic limit.",
    }


@LAYOUTS
async def test_a_socks5_connect_shares_the_proxy_port_with_http_clients(
    cluster: Cluster,
    start: Layout,
    socks_upstream: FakeSocksUpstream,
    target: FakeTarget,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    roles = await start(cluster, **LOOPBACK_VENDOR)
    # A vendor whose proxies are SOCKS5 themselves.
    pool = await create_session_pool(
        roles, socks_upstream.account, port=socks_upstream.port, protocol=ProxyProtocol.SOCKS5
    )
    session = pool.with_params(sessid="5005")

    rep, body = await socks_fetch_in_tunnel(
        roles.gateway, pool, target, "/e2e/socks", username=session
    )
    status_line, tunnelled = await fetch_in_tunnel(
        roles.gateway, pool, target, "/e2e/http", username=session
    )

    assert rep == Rep.SUCCEEDED and json.loads(body) == {"method": "GET", "path": "/e2e/socks"}
    assert status_line == b"HTTP/1.1 200 Connection Established"
    assert json.loads(tunnelled) == {"method": "GET", "path": "/e2e/http"}
    # Both reached the vendor's SOCKS5 port as a CONNECT to the site, in the session's one vendor session.
    assert [(request.command, request.target) for request in socks_upstream.requests] == [
        (Command.CONNECT, target.authority)
    ] * 2
    assert len({request.username for request in socks_upstream.requests}) == 1
    totals = await totals_after(db_session_factory, pool.project_id, 2)
    assert (totals.request_count, totals.success_count, totals.failure_count) == (2, 2, 0)


@LAYOUTS
async def test_with_location_preflight_an_association_is_checked_through_a_tcp_echo_in_its_vendor_session(
    cluster: Cluster,
    start: Layout,
    upstream: FakeUpstream,
    socks_upstream: FakeSocksUpstream,
    target: FakeTarget,
    quic_site: tuple[str, int],
) -> None:
    roles = await start(cluster, **LOOPBACK_VENDOR)
    # The echo cannot place the exit (TEST-NET-3), and unknown exits are refused when a place was asked.
    pool = await udp_pool(
        roles,
        upstream,
        socks_upstream,
        project={"location_preflight": True, "location_unknown": "refuse"},
    )

    # No place asked: the echo only observes the exit, and the association goes up in the vendor session it echoed in.
    client = await UdpClient.associate(
        roles.gateway, pool, username=pool.with_params(sessid="6006")
    )
    client.send(quic_site, b"checked")
    _, answer = await client.receive()
    await client.close()
    assert FakeUdpTarget.read(answer)[1] == b"checked"
    (echo,) = [request for request in upstream.carried if request.target == target.url(ECHO_PATH)]
    (association,) = socks_upstream.associations
    assert association.username == f"{echo.username}{UDP_SUFFIX}"

    # A country the echo cannot place is refused before the vendor's SOCKS5 port is asked, and logged as a mismatch.
    rep = await refused_association(
        roles.gateway, pool, username=pool.with_params(sessid="6007", cc="au")
    )
    assert rep == Rep.NOT_ALLOWED
    assert len(socks_upstream.requests) == 1
    echoes = [request for request in upstream.carried if request.target == target.url(ECHO_PATH)]
    assert len(echoes) == 2 and echoes[1].username != echo.username
    (record,) = await failure_examples(roles.api, pool.project_id, "preflight_mismatch")
    assert (
        record["method"],
        record["target"],
        record["session_id"],
        record["location"],
        record["step"],
    ) == (
        "UDP ASSOCIATE",
        "udp",
        "6007",
        "AU",
        "preflight",
    )


@LAYOUTS
async def test_a_gateway_whose_relay_is_off_answers_an_association_as_not_supported_and_serves_tcp(
    cluster: Cluster,
    start: Layout,
    upstream: FakeUpstream,
    socks_upstream: FakeSocksUpstream,
    target: FakeTarget,
) -> None:
    """As every gateway runs unless its deployment turns the relay on: the client hears at once to use TCP, and nothing
    is logged."""
    roles = await start(cluster, provider_egress_allow_private=True)
    pool = await udp_pool(roles, upstream, socks_upstream)
    session = pool.with_params(sessid="7007")

    assert (
        await refused_association(roles.gateway, pool, username=session)
        == Rep.COMMAND_NOT_SUPPORTED
    )
    status_line, tunnelled = await fetch_in_tunnel(
        roles.gateway, pool, target, "/e2e/tcp", username=session
    )

    assert status_line == b"HTTP/1.1 200 Connection Established"
    assert json.loads(tunnelled) == {"method": "GET", "path": "/e2e/tcp"}
    # The vendor's SOCKS5 port was never asked; the refusal is counted on the gateway, not as a failure.
    assert socks_upstream.requests == []
    snapshot = roles.gateway.gateway.snapshot()
    assert snapshot.udp_associate_refused == {"relay_off": 1}
    assert snapshot.failures_by_kind == {}

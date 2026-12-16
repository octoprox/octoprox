# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""HTTP/3 end to end against the echo's HTTP/3: a client's QUIC connections named on the Hosts page, and an association's
location check, which the echo's Alt-Svc moves from TCP to the vendor's relay.

On one process of role ``all`` and on one process per role, the echo endpoint is HTTPS whose answers advertise
Octoprox's HTTP/3 echo beside it. Each HTTP/3 connection a client makes through an association counts on the Hosts page
under the site name its SOCKS5 UDP header or else its TLS handshake gives. With location preflight on, an association
is first checked through a TCP echo in its vendor session, whose answer teaches the gateway the echo's HTTP/3; the next
is checked by an HTTP/3 echo through the vendor's UDP relay, in the vendor association it opened, before the client is
answered. An HTTP/3 echo that gets no answer refuses the association, with nothing falling back to TCP.
"""

from __future__ import annotations

import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.core import socks5
from api.core.config import Settings
from api.core.socks5 import Command, Rep
from api.core.udp_relay import QUIC_PORT
from api.core.vendor_udp import VendorAssociation
from api.geo import relay_echo
from api.providers.sdk import sources
from tests.e2e.fakes import (
    LOOPBACK,
    QUIC_ECHO_HOST,
    QUIC_ECHO_PATH,
    FakeQuicEcho,
    FakeSocksUpstream,
    FakeUdpTarget,
    FakeUpstream,
)
from tests.e2e.harness import (
    CLIENT_TIMEOUT_SECONDS,
    FLUSHED_WITHIN_SECONDS,
    SLACK_SECONDS,
    Cluster,
    Pool,
    Process,
    Roles,
    UdpClient,
    eventually,
    failure_examples,
    refused_association,
    socks_request,
    start_all_in_one,
    start_split,
    totals_after,
    until,
)
from tests.e2e.test_udp_relay import LOOPBACK_VENDOR, UDP_SUFFIX, udp_pool
from tests.geo.test_echo import http3_settings

pytestmark = pytest.mark.e2e

# Starts a layout of processes with settings overrides: returns where the admin writes and the client connects.
type Layout = Callable[..., Awaitable[Roles]]
LAYOUTS = pytest.mark.parametrize("start", [start_all_in_one, start_split], ids=["all", "split"])

# The project's location check: every association is checked, and passes where it asked for no place.
CHECKED = {"location_preflight": True, "location_unknown": "refuse"}
# Every outcome of the gateway's checks over HTTP/3 through a relay, none counted: each test adds the one it expects.
NO_ECHOES = {"ok": 0, "error_status": 0, "handshake_failed": 0, "failed": 0, "timeout": 0}
# A site name a client's SOCKS5 UDP header gives the echo's HTTP/3, other than the one its handshake asks for.
HEADER_SITE = "h3.e2e.test"
# The address the resolver near the exit gives it, which the gateway's relay pins its datagrams to.
HEADER_SITE_ADDRESS = "142.250.70.120"


@pytest.fixture
async def quic_echo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, socks_upstream: FakeSocksUpstream
) -> AsyncIterator[FakeQuicEcho]:
    """The echo endpoint, HTTPS and HTTP/3 under one certificate every process of the test trusts; the vendor's relay
    resolves its name, as the vendor does for a TCP echo's CONNECT.

    A test asks for it before ``cluster``, so it outlives every process.
    """
    settings = Settings(_env_file=None, host=LOOPBACK, **http3_settings(tmp_path))  # type: ignore[call-arg]
    echo = FakeQuicEcho(settings)
    await echo.start()
    certificate = Path(settings.geo_echo_http3_cert_path)
    monkeypatch.setattr(
        sources, "shared_ssl_context", lambda: ssl.create_default_context(cafile=certificate)
    )
    monkeypatch.setattr(
        relay_echo,
        "RelayEchoClient",
        partial(relay_echo.RelayEchoClient, cadata=certificate.read_bytes()),
    )
    socks_upstream.routes[socks5.host_port(*echo.authority)] = (LOOPBACK, echo.h3.port)
    yield echo
    await echo.stop()


def h3_authority(gateway: Process) -> tuple[str, int] | None:
    """Where the gateway holds that the echo speaks HTTP/3, as the Alt-Svc of the echo answers it read says."""
    geo = gateway.node.geo
    assert geo is not None
    return geo.geo_service.h3_authority()


def echo_settings(echo: FakeQuicEcho) -> dict[str, Any]:
    """Every process's settings: the vendor on loopback, and the echo URL the HTTPS twin, read as Octoprox's own echo."""
    return {**LOOPBACK_VENDOR, "geo_lookup_url": echo.url, "geo_lookup_ip_path": "ip"}


async def relays(client: UdpClient, site: tuple[str, int], payload: bytes) -> None:
    """``payload`` reaches the site through the association and its answer comes back."""
    client.send(site, payload)
    header, _ = await client.receive()
    assert (header.host, header.port) == site


def tcp_echoes(upstream: FakeUpstream, echo: FakeQuicEcho) -> list[str | None]:
    """The vendor session usernames the vendor's HTTP proxy carried a TCP echo's CONNECT as, in order."""
    authority = f"{QUIC_ECHO_HOST}:{echo.port}"
    return [
        request.username
        for request in upstream.carried
        if (request.method, request.target) == ("CONNECT", authority)
    ]


def h3_echo_datagrams(socks_upstream: FakeSocksUpstream, echo: FakeQuicEcho) -> set[str]:
    """The usernames of the vendor associations that carried datagrams to the echo's HTTP/3 authority."""
    authority = socks5.host_port(*echo.authority)
    return {
        datagram.username
        for datagram in socks_upstream.datagrams
        if datagram.destination == authority
    }


async def hosts_page(
    api: Process, project_id: str, traffic: tuple[int, int]
) -> dict[str, dict[str, Any]]:
    """The project's rows on the Hosts page by host, once their bytes add up to ``traffic`` (sent, received); fails the
    test after ``FLUSHED_WITHIN_SECONDS``."""

    async def listed() -> dict[str, dict[str, Any]] | None:
        response = await api.http.get(f"/api/v1/projects/{project_id}/metrics/hosts")
        assert response.status_code == 200, response.text
        rows = {row["host"]: row for row in response.json()["hosts"]}
        added = (
            sum(row["bytes_sent"] for row in rows.values()),
            sum(row["bytes_received"] for row in rows.values()),
        )
        return rows if added == traffic else None

    return await eventually(
        listed, within=FLUSHED_WITHIN_SECONDS, what="the association's bytes on the Hosts page"
    )


async def learned_http3(
    roles: Roles, pool: Pool, echo: FakeQuicEcho, site: tuple[str, int], session: str
) -> None:
    """An association checked through a TCP echo, the echo advertising nothing yet; its answer's Alt-Svc teaches the
    gateway where the echo speaks HTTP/3."""
    client = await UdpClient.associate(
        roles.gateway, pool, username=pool.with_params(sessid=session)
    )
    await relays(client, site, b"checked over tcp")
    await client.close()
    assert len(echo.tcp_echoes) == 1 and echo.h3_echoes == 0
    assert h3_authority(roles.gateway) == echo.authority


@LAYOUTS
async def test_each_http3_connection_through_an_association_counts_on_the_host_row_of_its_site_name(
    quic_echo: FakeQuicEcho,
    cluster: Cluster,
    start: Layout,
    upstream: FakeUpstream,
    socks_upstream: FakeSocksUpstream,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    roles = await start(cluster, **LOOPBACK_VENDOR)
    pool = await udp_pool(roles, upstream, socks_upstream)
    # The vendor's relay reaches the echo's HTTP/3 by its address, and by the one the header's name has near the exit.
    socks_upstream.names[HEADER_SITE] = HEADER_SITE_ADDRESS
    for host in (LOOPBACK, HEADER_SITE_ADDRESS):
        socks_upstream.routes[socks5.host_port(host, QUIC_PORT)] = (LOOPBACK, quic_echo.h3.port)
    control = await socks_request(
        roles.gateway, pool, Command.UDP_ASSOCIATE, username=pool.with_params(sessid="9001")
    )
    assert control.reply.rep == Rep.SUCCEEDED
    # The gateway's relay is a SOCKS5 relay as a vendor's is; the client trusts the echo's certificate, as the fixture
    # made every one do.
    association = VendorAssociation(
        control.reader, control.writer, (control.reply.host, control.reply.port)
    )
    client = relay_echo.RelayEchoClient()

    # Two connections, each its own client port and so its own vendor association: one sends to the echo's address, so
    # its handshake names the site; the other names a site in its header, which wins over the one its handshake asks
    # for, and is looked up once near the exit, its datagrams pinned to that address.
    for host in (LOOPBACK, HEADER_SITE):
        answer = await client.get(
            association,
            f"https://{QUIC_ECHO_HOST}{QUIC_ECHO_PATH}",
            (host, QUIC_PORT),
            CLIENT_TIMEOUT_SECONDS,
        )
        assert answer.status_code == 200
    await control.close()

    # The association is the project's one request; each connection is one answered request on its site's row, and the
    # association's bytes are all on those rows, counted once.
    totals = await totals_after(db_session_factory, pool.project_id, 1)
    assert (totals.request_count, totals.success_count) == (1, 1)
    rows = await hosts_page(roles.api, pool.project_id, (totals.bytes_sent, totals.bytes_received))
    assert set(rows) == {QUIC_ECHO_HOST, HEADER_SITE}
    for row in rows.values():
        assert (row["request_count"], row["success_count"], row["failure_count"]) == (1, 1, 0)
        assert row["bytes_sent"] > 0 and row["bytes_received"] > 0
    assert roles.gateway.gateway.snapshot().udp_connections == {"handshake": 1, "header": 1}
    assert socks_upstream.lookups == [HEADER_SITE]
    assert roles.gateway.gateway.snapshot().udp_lookups == {"pinned": 1}
    destinations = {datagram.destination for datagram in socks_upstream.datagrams}
    assert socks5.host_port(HEADER_SITE_ADDRESS, QUIC_PORT) in destinations
    assert socks5.host_port(HEADER_SITE, QUIC_PORT) not in destinations
    # Both vendor associations are in the session's one vendor session.
    first, second = socks_upstream.associations
    assert first.username == second.username


@LAYOUTS
async def test_an_association_is_checked_over_http3_through_the_vendors_relay_once_the_echo_advertised_it(
    quic_echo: FakeQuicEcho,
    cluster: Cluster,
    start: Layout,
    upstream: FakeUpstream,
    socks_upstream: FakeSocksUpstream,
    udp_target: FakeUdpTarget,
    quic_site: tuple[str, int],
) -> None:
    roles = await start(cluster, **echo_settings(quic_echo))
    pool = await udp_pool(roles, upstream, socks_upstream, project=CHECKED)
    gateway = roles.gateway.gateway
    assert h3_authority(roles.gateway) is None

    # First the TCP echo, in the session's vendor session, before the vendor's association: nothing went over HTTP/3.
    await learned_http3(roles, pool, quic_echo, quic_site, "7001")
    (tcp_session,) = tcp_echoes(upstream, quic_echo)
    (first,) = socks_upstream.associations
    assert first.username == f"{tcp_session}{UDP_SUFFIX}"
    assert h3_echo_datagrams(socks_upstream, quic_echo) == set()
    assert gateway.snapshot().h3_echo is None

    # Then the HTTP/3 echo through the vendor's relay, in the association it checks, before the client is answered.
    client = await UdpClient.associate(
        roles.gateway, pool, username=pool.with_params(sessid="7002")
    )
    second = socks_upstream.associations[1]
    assert quic_echo.h3_echoes == 1 and h3_echo_datagrams(socks_upstream, quic_echo) == {
        second.username
    }
    await relays(client, quic_site, b"checked over http/3")
    await client.close()
    # The client's datagrams went through a vendor association of their own in the same vendor session: the one the echo
    # went through carried none of them.
    assert socks_upstream.associations[2].username == second.username

    # No TCP echo ran for it, and the gateway counted its check.
    assert len(quic_echo.tcp_echoes) == 1
    assert second.username != first.username and second.username.endswith(UDP_SUFFIX)
    assert gateway.snapshot().h3_echo == {**NO_ECHOES, "ok": 1}
    assert [received for received, _ in udp_target.received] == [
        b"checked over tcp",
        b"checked over http/3",
    ]


@LAYOUTS
async def test_an_http3_echo_that_gets_no_answer_refuses_the_association(
    quic_echo: FakeQuicEcho,
    cluster: Cluster,
    start: Layout,
    upstream: FakeUpstream,
    socks_upstream: FakeSocksUpstream,
    quic_site: tuple[str, int],
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    roles = await start(cluster, **echo_settings(quic_echo))
    pool = await udp_pool(roles, upstream, socks_upstream, project=CHECKED)
    await learned_http3(roles, pool, quic_echo, quic_site, "8001")

    # The HTTP/3 echo goes down while the gateway still holds its Alt-Svc.
    await quic_echo.h3.stop()
    rep = await refused_association(roles.gateway, pool, username=pool.with_params(sessid="8002"))

    # Refused as a timeout, after the vendor's association was opened for the echo and closed with the refusal; no TCP
    # echo stood in for it.
    assert rep == Rep.TTL_EXPIRED
    _, checked = socks_upstream.associations
    await until(checked.ended.is_set, within=SLACK_SECONDS, what="the vendor's association ended")
    assert h3_echo_datagrams(socks_upstream, quic_echo) == {checked.username}
    assert len(quic_echo.tcp_echoes) == 1
    assert roles.gateway.gateway.snapshot().h3_echo == {**NO_ECHOES, "timeout": 1}
    (record,) = await failure_examples(roles.api, pool.project_id, "upstream_timeout")
    assert (
        record["method"],
        record["target"],
        record["session_id"],
        record["status"],
        record["step"],
    ) == (
        "UDP ASSOCIATE",
        "udp",
        "8002",
        504,
        "preflight",
    )
    assert (record["connector_id"], record["proxy_id"]) == (pool.connector_id, pool.proxy_id)
    assert (
        record["message"]
        == "No answer from the HTTP/3 echo through the vendor's UDP relay within 4 seconds"
    )
    # A failed request of the connector beside the one checked over TCP.
    totals = await totals_after(db_session_factory, pool.project_id, 2)
    assert (totals.request_count, totals.success_count, totals.failure_count) == (2, 1, 1)

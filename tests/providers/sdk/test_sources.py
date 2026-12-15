# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for the clients that check a proxy's exit: one TLS context, however many clients, and the vendor's own answer
when it fails the echo."""

import ssl
import time
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from python_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError

from api.core.http_tunnel import TunnelRefusedError
from api.geo.alt_svc import AltSvcMemory
from api.providers.sdk.descriptor import IpDiscoverySpec
from api.providers.sdk.sources import (
    IpDiscoverer,
    _proxy_ssl_context,
    default_proxied_client_factory,
    echo_client_factory,
    httpx_proxy,
    shared_ssl_context,
)
from tests.core.test_http_tunnel import _vendor


@pytest.mark.parametrize("factory", [default_proxied_client_factory, echo_client_factory])
@pytest.mark.parametrize(
    "proxy_url",
    ["http://u:p@127.0.0.1:8080", "https://u:p@127.0.0.1:8443", "socks5://u:p@127.0.0.1:1080"],
)
def test_a_client_per_check_builds_no_tls_context(
    proxy_url: str, factory: Callable[[str, float], httpx.AsyncClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    shared_ssl_context()
    _proxy_ssl_context()
    built: list[Any] = []
    real = ssl.create_default_context

    def counting(*args: Any, **kwargs: Any) -> ssl.SSLContext:
        built.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", counting)
    for _ in range(3):
        factory(proxy_url, 5.0)
    assert built == []


def test_only_an_https_proxy_carries_the_shared_proxy_context() -> None:
    context = httpx_proxy("https://u:p@proxy.example:8443").ssl_context
    assert context is _proxy_ssl_context()
    assert httpx_proxy("https://u:p@other.example:8443").ssl_context is context
    # httpcore's default for a proxy, system CAs included, not certifi alone.
    assert context is not shared_ssl_context()
    # httpcore refuses a context for an http:// proxy: there is no TLS to it.
    assert httpx_proxy("http://u:p@proxy.example:8080").ssl_context is None


def _refusing_discoverer() -> IpDiscoverer:
    def factory(proxy_url: str, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(400)), timeout=timeout)

    return IpDiscoverer(IpDiscoverySpec(), client_factory=factory)


@pytest.mark.parametrize(
    ("log_context", "level"),
    [
        # One echo per request: its failure refuses the request wherever the rules could have, which the Failures page counts.
        ({"proxy_id": "p1", "preflight": True}, "debug"),
        # The health checker and attribution check a proxy now and then: still worth a warning.
        ({"proxy_id": "p1"}, "warning"),
    ],
)
async def test_a_failed_preflight_echo_is_logged_at_debug(log_context: dict[str, Any], level: str) -> None:
    with patch("api.providers.sdk.sources.logger") as logger:
        ip, _place = await _refusing_discoverer().discover_with_place("http://u:p@proxy:8080", log_context=log_context)

    assert ip is None
    getattr(logger, level).assert_called_once_with("IP discovery returned an error", status_code=400, **log_context)
    assert not getattr(logger, "warning" if level == "debug" else "debug").called


@pytest.mark.parametrize(
    "error",
    [ProxyError("General SOCKS server failure"), ProxyConnectionError(None, "Couldn't connect to proxy"), ProxyTimeoutError("Proxy connection timed out")],
    ids=["refused", "unreachable", "timeout"],
)
async def test_a_failed_socks_echo_is_a_failure_not_an_exception(error: Exception) -> None:
    """python-socks raises its own errors, which httpx does not wrap; they fail the echo like any other."""

    def raising(request: httpx.Request) -> httpx.Response:
        raise error

    def factory(proxy_url: str, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(raising), timeout=timeout)

    ip, place = await IpDiscoverer(IpDiscoverySpec(), client_factory=factory).discover_with_place(
        "socks5://u:p@proxy:1080", log_context={"preflight": True}
    )
    assert (ip, place) == (None, None)


UPSTREAM_FAILURES = [
    TunnelRefusedError(400, "Bad Request", "no upstream available"),
    ProxyError("General SOCKS server failure"),
    ProxyConnectionError(None, "Couldn't connect to proxy"),
    ProxyTimeoutError("Proxy connection timed out"),
    TimeoutError(),
]


def _failing_discoverer(error: Exception) -> IpDiscoverer:
    def raising(request: httpx.Request) -> httpx.Response:
        raise error

    def factory(proxy_url: str, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(raising), timeout=timeout)

    return IpDiscoverer(IpDiscoverySpec(), client_factory=factory)


class TestRaiseUpstream:
    """Preflight asks for the upstream's failure of the echo: its request through the upstream would fail the same way."""

    @pytest.mark.parametrize("error", UPSTREAM_FAILURES, ids=["vendor-400", "socks", "unreachable", "socks-timeout", "timeout"])
    async def test_the_upstream_failing_the_echo_is_raised(self, error: Exception) -> None:
        with pytest.raises(type(error)) as raised:
            await _failing_discoverer(error).discover_with_place("http://u:p@proxy:8080", raise_upstream=True)
        assert raised.value is error

    @pytest.mark.parametrize(
        "error",
        [
            httpx.ConnectError("echo endpoint down"),
            httpx.ReadTimeout("echo endpoint slow"),
            httpx.RemoteProtocolError("bad"),
            # python-socks runs the echo endpoint's TLS handshake on a SOCKS upstream and lets its failure through.
            ssl.SSLCertVerificationError("certificate verify failed"),
        ],
        ids=["connect", "read-timeout", "protocol", "socks-echo-tls"],
    )
    async def test_an_echo_failing_past_the_upstream_is_no_ip(self, error: Exception) -> None:
        ip, place = await _failing_discoverer(error).discover_with_place("http://u:p@proxy:8080", raise_upstream=True)
        assert (ip, place) == (None, None)

    async def test_an_error_status_from_the_echo_is_no_ip(self) -> None:
        ip, _place = await _refusing_discoverer().discover_with_place("http://u:p@proxy:8080", raise_upstream=True)
        assert ip is None


class TestEchoClient:
    async def test_an_https_echo_through_an_http_proxy_keeps_what_the_vendor_said(self) -> None:
        heard: list[bytes] = []
        answer = b"HTTP/1.1 400 Bad Request\r\nContent-Length: 21\r\n\r\nno upstream available"
        async with _vendor(answer, heard) as port:
            discoverer = IpDiscoverer(IpDiscoverySpec(url="https://echo.example/ip"))
            with pytest.raises(TunnelRefusedError) as refused:
                await discoverer.discover_with_place(f"http://u:p@127.0.0.1:{port}", raise_upstream=True)

        assert (str(refused.value), refused.value.vendor_message) == ("400 Bad Request", "no upstream available")
        assert heard[0].startswith(b"CONNECT echo.example:443 HTTP/1.1\r\n")

    async def test_an_http_echo_is_forwarded_as_before(self) -> None:
        """A plain http:// echo is sent to the vendor to forward, not tunnelled; its refusal is an answer like any other."""
        heard: list[bytes] = []
        async with _vendor(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n", heard) as port:
            discoverer = IpDiscoverer(IpDiscoverySpec(url="http://echo.example/ip"))
            ip, _place = await discoverer.discover_with_place(f"http://u:p@127.0.0.1:{port}", raise_upstream=True)

        assert ip is None
        assert heard[0].startswith(b"GET http://echo.example/ip HTTP/1.1\r\n")


ECHO = "https://echo.example/ip"


def _answering(response: httpx.Response) -> Callable[[str, float], httpx.AsyncClient]:
    def factory(proxy_url: str, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response), timeout=timeout)

    return factory


class TestAltSvc:
    """Every echo answer the discoverer reads says whether the echo speaks HTTP/3, for the gateway's next UDP check."""

    async def test_a_tcp_answer_teaches_where_the_echo_speaks_http3(self) -> None:
        memory = AltSvcMemory()
        answer = httpx.Response(200, json={"ip": "203.0.113.7"}, headers={"Alt-Svc": 'h3=":8443"; ma=60'})
        discoverer = IpDiscoverer(IpDiscoverySpec(url=ECHO, ip_path="ip"), client_factory=_answering(answer), alt_svc=memory)

        assert await discoverer.discover_with_place("http://u:p@proxy:8080") == ("203.0.113.7", None)

        assert memory.h3_authority(ECHO, time.monotonic()) == ("echo.example", 8443)
        assert memory.h3_authority(ECHO, time.monotonic() + 61) is None

    async def test_clear_forgets_it_and_an_answer_without_the_header_changes_nothing(self) -> None:
        memory = AltSvcMemory()
        memory.learn(ECHO, 'h3=":8443"', time.monotonic())
        silent = IpDiscoverer(
            IpDiscoverySpec(url=ECHO), client_factory=_answering(httpx.Response(200, json={"ip": "203.0.113.7"})),
            alt_svc=memory,
        )
        await silent.discover_with_place("http://u:p@proxy:8080")
        assert memory.h3_authority(ECHO, time.monotonic()) == ("echo.example", 8443)

        # An error answer is still the echo's own word about its alternatives.
        clearing = IpDiscoverer(
            IpDiscoverySpec(url=ECHO), client_factory=_answering(httpx.Response(503, headers={"Alt-Svc": "clear"})),
            alt_svc=memory,
        )
        assert await clearing.discover_with_place("http://u:p@proxy:8080") == (None, None)
        assert memory.h3_authority(ECHO, time.monotonic()) is None


class _RelayClient:
    """The HTTP/3 client as the discoverer uses it: answers ``response``, or raises ``error``."""

    def __init__(self, response: httpx.Response | None = None, error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.calls: list[tuple[Any, str, tuple[str, int], float]] = []

    async def get(self, vendor: Any, url: str, authority: tuple[str, int], timeout: float) -> httpx.Response:
        self.calls.append((vendor, url, authority, timeout))
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response


def _through_relay(client: _RelayClient, memory: AltSvcMemory | None = None) -> IpDiscoverer:
    spec = IpDiscoverySpec(url=ECHO, ip_path="ip", country_path="country", timeout_seconds=7.0)
    return IpDiscoverer(spec, alt_svc=memory, relay_echo=lambda: client)  # type: ignore[arg-type, return-value]


class TestDiscoverThroughRelay:
    VENDOR = object()
    AUTHORITY = ("echo.example", 8443)

    async def test_the_answer_is_read_as_a_tcp_ones_and_teaches_the_memory(self) -> None:
        memory = AltSvcMemory()
        client = _RelayClient(
            httpx.Response(200, json={"ip": "203.0.113.7", "country": "AU"}, headers={"Alt-Svc": 'h3=":8443"; ma=5'})
        )

        ip, place = await _through_relay(client, memory).discover_through_relay(
            self.VENDOR, self.AUTHORITY  # type: ignore[arg-type]
        )

        assert ip == "203.0.113.7" and place is not None and place.country == "AU"
        # The spec's timeout when none is given.
        assert client.calls == [(self.VENDOR, ECHO, self.AUTHORITY, 7.0)]
        assert memory.h3_authority(ECHO, time.monotonic()) == ("echo.example", 8443)

    @pytest.mark.parametrize("status", [404, 400, 503])
    async def test_an_error_or_no_ip_is_no_ip(self, status: int) -> None:
        for response in (httpx.Response(status), httpx.Response(200, json={"origin": "?"})):
            ip, _place = await _through_relay(_RelayClient(response)).discover_through_relay(
                self.VENDOR, self.AUTHORITY, raise_upstream=True  # type: ignore[arg-type]
            )
            assert ip is None

    @pytest.mark.parametrize("error", [TimeoutError("silent relay"), OSError(24, "Too many open files")], ids=["silent", "socket"])
    async def test_a_silent_relay_or_a_failed_socket_is_raised_for_preflight(self, error: Exception) -> None:
        client = _RelayClient(error=error)
        with pytest.raises(type(error)) as raised:
            await _through_relay(client).discover_through_relay(
                self.VENDOR, self.AUTHORITY, timeout=4.0, raise_upstream=True  # type: ignore[arg-type]
            )
        assert raised.value is error and client.calls[0][3] == 4.0
        # Without raise_upstream it is no IP, as for a TCP echo.
        assert await _through_relay(client).discover_through_relay(self.VENDOR, self.AUTHORITY) == (None, None)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "error",
        [httpx.ConnectError("The HTTP/3 handshake with the echo failed"), httpx.RemoteProtocolError("closed")],
        ids=["handshake", "closed"],
    )
    async def test_the_echo_failing_past_the_relay_is_no_ip(self, error: Exception) -> None:
        with patch("api.providers.sdk.sources.logger") as logger:
            ip, place = await _through_relay(_RelayClient(error=error)).discover_through_relay(
                self.VENDOR, self.AUTHORITY, raise_upstream=True, log_context={"preflight": True}  # type: ignore[arg-type]
            )
        assert (ip, place) == (None, None)
        logger.debug.assert_called_once_with("IP discovery request failed", error=str(error), preflight=True)

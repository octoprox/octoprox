# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for the outbound request policy."""

import asyncio
from collections.abc import Callable

import httpx
import pytest

from api.providers.sdk import egress
from api.providers.sdk.egress import (
    EgressDeniedError,
    EgressGuard,
    EgressPolicy,
    FetchError,
    is_public_address,
)

# Captured before any test patches the module attribute, so repeated patching does not nest.
_REAL_CLIENT = httpx.AsyncClient
# A public address every name resolves to while a test serves pages.
ADDRESS = "93.184.216.34"


@pytest.mark.parametrize(
    ("address", "public"),
    [
        ("8.8.8.8", True),
        ("10.0.0.1", False),
        ("127.0.0.1", False),
        ("169.254.169.254", False),
        ("192.168.1.10", False),
        ("172.16.5.5", False),
        ("::1", False),
        ("fe80::1", False),
        ("2606:4700::1111", True),
        ("::ffff:10.0.0.1", False),
        ("not-an-ip", False),
    ],
)
def test_is_public_address(address: str, public: bool) -> None:
    assert is_public_address(address) is public


def test_static_checks_enforce_https_and_public_literals() -> None:
    guard = EgressGuard()
    assert guard.check_static("https://api.example.com/x") == "api.example.com"
    with pytest.raises(EgressDeniedError):
        guard.check_static("http://api.example.com/x")
    with pytest.raises(EgressDeniedError):
        guard.check_static("https://169.254.169.254/latest/meta-data")
    with pytest.raises(EgressDeniedError):
        guard.check_static("https://localhost/admin")
    with pytest.raises(EgressDeniedError):
        guard.check_static("ftp://api.example.com/x")


def test_relaxed_policy_allows_private_and_http() -> None:
    guard = EgressGuard(EgressPolicy(allow_http=True, allow_private=True, pin_dns=False))
    assert guard.check_static("http://127.0.0.1:8000/") == "127.0.0.1"


async def test_resolve_rejects_private_resolution() -> None:
    guard = EgressGuard(EgressPolicy())
    with pytest.raises(EgressDeniedError):
        await guard.resolve("https://127.0.0.1/")


async def test_resolve_pins_literal_address() -> None:
    guard = EgressGuard(EgressPolicy())
    target = await guard.resolve("https://8.8.8.8/dns-query")
    assert target.address == "8.8.8.8"
    assert target.hostname == "8.8.8.8"


async def test_relaxed_policy_skips_lookup() -> None:
    guard = EgressGuard(EgressPolicy(allow_http=True, allow_private=True, pin_dns=False))
    target = await guard.resolve("https://does-not-resolve.invalid/path")
    assert target.hostname == "does-not-resolve.invalid"
    assert str(target.url) == "https://does-not-resolve.invalid/path"


Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Callable[[Handler], list[httpx.Request]]:
    """Answers every fetch with a handler, every name resolving to :data:`ADDRESS`; the requests it was sent."""

    def use(handler: Handler) -> list[httpx.Request]:
        seen: list[httpx.Request] = []

        async def recording(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            response = handler(request)
            return await response if asyncio.iscoroutine(response) else response  # type: ignore[no-any-return]

        async def lookup(hostname: str, port: int) -> list[str]:
            return [ADDRESS]

        monkeypatch.setattr(EgressGuard, "_lookup", staticmethod(lookup))
        monkeypatch.setattr(
            egress.httpx, "AsyncClient", lambda **kwargs: _REAL_CLIENT(transport=httpx.MockTransport(recording), **kwargs)
        )
        return seen

    return use


class TestFetch:
    async def test_one_get_at_the_vetted_address_with_the_name_as_host_and_sni(
        self, serve: Callable[[Handler], list[httpx.Request]]
    ) -> None:
        seen = serve(lambda request: httpx.Response(200, content=b'{"a": 1}', headers={"Cache-Control": "max-age=60"}))

        page = await EgressGuard().fetch("https://app.example.com/client", max_bytes=100, timeout_seconds=5)

        assert (page.body, page.headers["cache-control"]) == (b'{"a": 1}', "max-age=60")
        [request] = seen
        assert (request.url.host, request.headers["host"], request.extensions["sni_hostname"]) == (
            ADDRESS, "app.example.com", "app.example.com"
        )

    @pytest.mark.parametrize(
        ("response", "reason"),
        [
            (httpx.Response(302, headers={"Location": "https://169.254.169.254/"}), "HTTP 302"),
            (httpx.Response(404), "HTTP 404"),
            (httpx.Response(200, content=b"x" * 101), "larger than 100 bytes"),
        ],
    )
    async def test_a_redirect_another_answer_or_too_much_is_refused(
        self, serve: Callable[[Handler], list[httpx.Request]], response: httpx.Response, reason: str
    ) -> None:
        seen = serve(lambda request: response)

        with pytest.raises(FetchError, match=reason):
            await EgressGuard().fetch("https://app.example.com/client", max_bytes=100, timeout_seconds=5)
        # A redirect is not followed.
        assert len(seen) == 1

    async def test_an_answer_too_slow_is_refused(self, serve: Callable[[Handler], list[httpx.Request]]) -> None:
        async def slow(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(5)
            return httpx.Response(200)

        serve(slow)  # type: ignore[arg-type]

        with pytest.raises(FetchError, match="did not answer within 0.05 s"):
            await EgressGuard().fetch("https://app.example.com/client", max_bytes=100, timeout_seconds=0.05)

    @pytest.mark.parametrize("url", ["http://app.example.com/client", "https://10.0.0.1/client", "https://localhost/client"])
    async def test_what_the_policy_refuses_is_never_fetched(self, url: str) -> None:
        with pytest.raises(EgressDeniedError):
            await EgressGuard().fetch(url, max_bytes=100, timeout_seconds=5)

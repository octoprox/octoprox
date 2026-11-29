# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Client documents: fetched through the egress guard, kept in Redis by URL for their max-age within bounds, and never
fetched past the install's window, save for an app holding a connection, or when the caller may only read what Redis
keeps."""

from __future__ import annotations

import hashlib

import httpx
import pytest

import api.core.rate_window
import api.oauth.documents
from api.db.redis import MCP_CLIENT_DOC_KEY, RedisClient
from api.oauth.consent import CODE_SECONDS, CONSENT_SECONDS
from api.oauth.documents import FETCHES_PER_WINDOW, ClientDocumentError, ClientDocuments
from api.providers.sdk.egress import EgressDeniedError, EgressGuard
from tests.conftest import Clock
from tests.models.test_oauth import CHATGPT_DOCUMENT, CLAUDE_CODE_DOCUMENT
from tests.oauth.conftest import Documents

# Epoch seconds at the start of a fetch window, so a test's fetches share one.
START = 1_800_000_000.0


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """The time the documents' freshness and the install's fetch window read."""
    clock = Clock(START)
    monkeypatch.setattr(api.oauth.documents, "time", clock)
    monkeypatch.setattr(api.core.rate_window, "time", clock)
    return clock


@pytest.fixture
def client_documents(redis_client: RedisClient) -> ClientDocuments:
    return ClientDocuments(redis_client)


class TestFetching:
    async def test_chatgpt_s_document_is_read_once_and_kept(
        self, client_documents: ClientDocuments, documents: Documents, clock: Clock
    ) -> None:
        url = documents.serve(CHATGPT_DOCUMENT)

        first = await client_documents.get(url, fetch=True)
        clock.now += 3599
        again = await client_documents.get(url, fetch=True)

        assert first == again
        assert first is not None and first.client_name == "ChatGPT"
        assert documents.fetched == [url]

    @pytest.mark.parametrize(
        ("cache_control", "fresh"),
        [
            (None, 3600),
            ("max-age=600", 600),
            ("public, max-age=5", 60),
            ("max-age=999999", 86_400),
            ("no-store", 60),
        ],
    )
    async def test_it_stays_fresh_for_its_max_age_within_bounds(
        self,
        client_documents: ClientDocuments,
        documents: Documents,
        clock: Clock,
        cache_control: str | None,
        fresh: int,
    ) -> None:
        url = documents.serve(CLAUDE_CODE_DOCUMENT, cache_control=cache_control)

        await client_documents.get(url, fetch=True)
        clock.now += fresh - 1
        await client_documents.get(url, fetch=True)
        clock.now += 2
        await client_documents.get(url, fetch=True)

        assert documents.fetched == [url, url]

    async def test_without_fetching_a_stale_copy_serves_and_no_copy_is_none(
        self, client_documents: ClientDocuments, documents: Documents, clock: Clock
    ) -> None:
        url = documents.serve(CLAUDE_CODE_DOCUMENT, cache_control="max-age=60")

        assert await client_documents.get(url, fetch=False) is None
        await client_documents.get(url, fetch=True)
        clock.now += 300
        # Kept past its freshness for a sign-in's wait, so the app's token request finds it.
        stale = await client_documents.get(url, fetch=False)

        assert stale is not None and stale.client_name == "Claude Code"
        assert documents.fetched == [url]

    @pytest.mark.parametrize(
        ("cache_control", "fresh"), [(None, 3600), ("no-store", 60), ("max-age=999999", 86_400)]
    )
    async def test_a_copy_outlives_its_freshness_by_a_whole_sign_in(
        self,
        client_documents: ClientDocuments,
        documents: Documents,
        redis_client: RedisClient,
        cache_control: str | None,
        fresh: int,
    ) -> None:
        """A sign-in started on the copy's last fresh second still finds it when its app trades the code."""
        url = documents.serve(CLAUDE_CODE_DOCUMENT, cache_control=cache_control)

        await client_documents.get(url, fetch=True)
        kept = await redis_client.client.ttl(
            MCP_CLIENT_DOC_KEY.format(digest=hashlib.sha256(url.encode()).hexdigest())
        )

        assert kept > fresh + CONSENT_SECONDS + CODE_SECONDS - 5


class TestRefusals:
    @pytest.mark.parametrize(
        ("page", "reason"),
        [
            (httpx.Response(404), "HTTP 404"),
            (httpx.Response(302, headers={"Location": "https://169.254.169.254/"}), "HTTP 302"),
            (httpx.Response(200, content=b"x" * 6000), "larger than 5120 bytes"),
            (httpx.Response(200, content=b"not json"), "Expecting value"),
            (
                httpx.Response(
                    200, json={**CLAUDE_CODE_DOCUMENT, "client_id": "https://evil.example/c"}
                ),
                "not the URL",
            ),
        ],
    )
    async def test_a_document_that_cannot_be_read_says_why_and_is_not_kept(
        self,
        client_documents: ClientDocuments,
        documents: Documents,
        page: httpx.Response,
        reason: str,
    ) -> None:
        url = str(CLAUDE_CODE_DOCUMENT["client_id"])
        documents.pages[url] = page

        with pytest.raises(ClientDocumentError, match=reason):
            await client_documents.get(url, fetch=True)
        assert await client_documents.get(url, fetch=False) is None

    @pytest.mark.parametrize(
        "answer",
        [
            ["10.20.30.40"],
            [],
            EgressDeniedError("DNS lookup failed for db.internal.example: [Errno 8] not known"),
        ],
        ids=["private", "unresolved", "lookup-failed"],
    )
    async def test_a_host_with_no_public_address_is_refused_without_naming_what_it_resolves_to(
        self,
        client_documents: ClientDocuments,
        monkeypatch: pytest.MonkeyPatch,
        answer: list[str] | Exception,
    ) -> None:
        """Anyone may start a sign-in, so the reason the person sees tells nothing of the install's own network."""

        async def internal(hostname: str, port: int) -> list[str]:
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(EgressGuard, "_lookup", staticmethod(internal))

        with pytest.raises(ClientDocumentError) as refused:
            await client_documents.get("https://db.internal.example/client", fetch=True)

        assert (
            str(refused.value)
            == "The app's client document could not be read: its host has no public address"
        )

    async def test_past_the_install_s_window_nothing_is_fetched(
        self, client_documents: ClientDocuments, documents: Documents, clock: Clock
    ) -> None:
        for n in range(FETCHES_PER_WINDOW):
            await client_documents.get(
                documents.serve({**CLAUDE_CODE_DOCUMENT, "client_id": f"https://app{n}.example/c"}),
                fetch=True,
            )

        url = documents.serve({**CLAUDE_CODE_DOCUMENT, "client_id": "https://late.example/c"})
        with pytest.raises(ClientDocumentError, match="Too many apps are signing in"):
            await client_documents.get(url, fetch=True)

        assert url not in documents.fetched
        clock.now += 600
        assert await client_documents.get(url, fetch=True) is not None

    async def test_a_fetch_for_a_connected_app_is_outside_the_install_s_window(
        self, client_documents: ClientDocuments, documents: Documents, clock: Clock
    ) -> None:
        """It takes none of the window's room and is fetched once the window is full."""
        connected = documents.serve(CHATGPT_DOCUMENT)
        for _ in range(3):
            await client_documents.fetch(connected, counted=False)
        for n in range(FETCHES_PER_WINDOW):
            await client_documents.get(
                documents.serve({**CLAUDE_CODE_DOCUMENT, "client_id": f"https://app{n}.example/c"}),
                fetch=True,
            )

        url = documents.serve({**CLAUDE_CODE_DOCUMENT, "client_id": "https://late.example/c"})
        with pytest.raises(ClientDocumentError, match="Too many apps are signing in"):
            await client_documents.get(url, fetch=True)
        again = await client_documents.fetch(connected, counted=False)

        assert again.client_name == "ChatGPT"
        assert documents.fetched.count(connected) == 4

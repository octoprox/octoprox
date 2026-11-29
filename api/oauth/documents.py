# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""App sign-in's client documents: an app's metadata at the URL that is its client id, fetched through the egress guard
and kept in Redis by URL, so every api reads one copy."""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import TYPE_CHECKING

import structlog
from pydantic import BaseModel

from api.core.rate_window import FixedWindow
from api.db.redis import MCP_CLIENT_DOC_KEY, MCP_DOCUMENT_FETCHES_KEY, MCP_SIGN_IN_LIMIT_TTL_SECONDS
from api.models.oauth import ClientDocument
from api.oauth.consent import CODE_SECONDS, CONSENT_SECONDS
from api.providers.sdk.egress import EgressDeniedError, EgressGuard, FetchError

if TYPE_CHECKING:
    from api.db.redis import RedisClient

logger = structlog.get_logger()

# What one fetch may read, and how long it may take.
DOCUMENT_MAX_BYTES = 5 * 1024
DOCUMENT_TIMEOUT_SECONDS = 5.0
# How long a document stays fresh: its max-age, held within these bounds, or an hour when it states none.
FRESH_SECONDS = (60, 86_400)
DEFAULT_FRESH_SECONDS = 3600
# Redis keeps a copy this long past its freshness: a sign-in's wait and its code's, so the token request of a sign-in
# started on the copy's last fresh second still finds the document.
_KEPT_SECONDS = CONSENT_SECONDS + CODE_SECONDS
# Why a document is refused when its host resolves to no public address: the guard's own words name the host's
# addresses, so they go to the log alone.
_NO_PUBLIC_ADDRESS = "its host has no public address"
# Documents every api together may fetch in one window, whoever asks: what sign-ins and apps with no connection yet can
# make the install fetch. A connected app's own token or revocation request fetches outside it.
FETCHES_PER_WINDOW = 60
FETCH_WINDOW_SECONDS = 600
_MAX_AGE = re.compile(r"(?:^|,)\s*max-age\s*=\s*\"?(\d+)", re.IGNORECASE)


class ClientDocumentError(Exception):
    """A client document that could not be read; the message says why, for the person signing in."""


class _Cached(BaseModel):
    """A document as Redis keeps it, with when it stops being fresh (epoch seconds)."""

    document: ClientDocument
    fresh_until: float


class ClientDocuments:
    """Reads apps' client documents: Redis's copy while fresh, else one guarded fetch within the install's window, save
    an uncounted :meth:`fetch` for an app holding a connection already."""

    def __init__(self, redis: RedisClient, guard: EgressGuard | None = None) -> None:
        self._redis = redis
        self._guard = guard or EgressGuard()
        self._fetches = FixedWindow(
            MCP_DOCUMENT_FETCHES_KEY,
            limit=FETCHES_PER_WINDOW,
            seconds=FETCH_WINDOW_SECONDS,
            ttl_seconds=MCP_SIGN_IN_LIMIT_TTL_SECONDS,
        )

    async def get(self, url: str, *, fetch: bool) -> ClientDocument | None:
        """The document at ``url`` (a client document URL): the cached copy while fresh, else fetched when ``fetch``;
        without ``fetch``, any copy Redis still keeps, stale or not, or None.

        A fetch that fails raises ClientDocumentError and caches nothing.
        """
        raw = await self._redis.client.get(_key(url))
        if raw is not None:
            cached = _Cached.model_validate_json(raw)
            if not fetch or cached.fresh_until > time.time():
                return cached.document
        if not fetch:
            return None
        return await self.fetch(url, counted=True)

    async def fetch(self, url: str, *, counted: bool) -> ClientDocument:
        """Fetch the document at ``url`` and keep it, ``counted`` against the install's window; an uncounted fetch is
        only for an app holding a connection already.

        A fetch that fails raises ClientDocumentError and caches nothing.
        """
        if counted and await self._fetches.hit(self._redis) is not None:
            raise ClientDocumentError(
                "Too many apps are signing in just now; try again in a few minutes"
            )
        try:
            page = await self._guard.fetch(
                url, max_bytes=DOCUMENT_MAX_BYTES, timeout_seconds=DOCUMENT_TIMEOUT_SECONDS
            )
            document = ClientDocument.of(url, json.loads(page.body))
        except (EgressDeniedError, FetchError, ValueError) as exc:
            # A JSON error is a ValueError, as is a document that names another client id.
            logger.info("Client document refused", url=url, reason=str(exc))
            reason = _NO_PUBLIC_ADDRESS if isinstance(exc, EgressDeniedError) else str(exc)
            raise ClientDocumentError(
                f"The app's client document could not be read: {reason}"
            ) from None
        fresh = _fresh_seconds(page.headers.get("cache-control"))
        entry = _Cached(document=document, fresh_until=time.time() + fresh)
        await self._redis.client.set(_key(url), entry.model_dump_json(), ex=fresh + _KEPT_SECONDS)
        return document


def _key(url: str) -> str:
    """The Redis key of the document at ``url``, by the URL's digest."""
    return MCP_CLIENT_DOC_KEY.format(digest=hashlib.sha256(url.encode("utf-8")).hexdigest())


def _fresh_seconds(cache_control: str | None) -> int:
    """How long a document stays fresh by its Cache-Control: its max-age within :data:`FRESH_SECONDS`, the least of
    them for no-store or no-cache, and an hour when it says nothing."""
    if cache_control is None:
        return DEFAULT_FRESH_SECONDS
    shortest, longest = FRESH_SECONDS
    match = _MAX_AGE.search(cache_control)
    if match is not None:
        return min(max(int(match.group(1)), shortest), longest)
    lowered = cache_control.lower()
    return shortest if "no-store" in lowered or "no-cache" in lowered else DEFAULT_FRESH_SECONDS

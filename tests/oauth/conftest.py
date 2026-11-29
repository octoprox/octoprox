# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Client documents served to the api's egress guard, every app host resolving to one public address."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from api.providers.sdk import egress
from api.providers.sdk.egress import EgressGuard

# Captured before any test patches the module attribute, so repeated patching does not nest.
_REAL_CLIENT = httpx.AsyncClient
# The public address every app host resolves to.
ADDRESS = "93.184.216.34"


class Documents:
    """The pages the egress guard is answered with, by URL, and the URLs it fetched; any other URL answers 404."""

    def __init__(self) -> None:
        self.pages: dict[str, httpx.Response] = {}
        self.fetched: list[str] = []

    def serve(self, document: dict[str, Any], *, cache_control: str | None = None) -> str:
        """Serve ``document`` at its client_id; the URL."""
        url = str(document["client_id"])
        headers = {"Cache-Control": cache_control} if cache_control else {}
        self.pages[url] = httpx.Response(
            200, content=json.dumps(document).encode(), headers=headers
        )
        return url

    def answer(self, request: httpx.Request) -> httpx.Response:
        # The guard connects to the vetted address and names the host in Host.
        url = f"https://{request.headers['host']}{request.url.path}"
        self.fetched.append(url)
        page = self.pages.get(url, httpx.Response(404))
        return httpx.Response(page.status_code, content=page.content, headers=page.headers)


@pytest.fixture
def documents(monkeypatch: pytest.MonkeyPatch) -> Documents:
    return serve_documents(monkeypatch)


def serve_documents(monkeypatch: pytest.MonkeyPatch) -> Documents:
    """Answer the egress guard's fetches from a :class:`Documents` for the rest of the test."""
    served = Documents()

    async def lookup(hostname: str, port: int) -> list[str]:
        return [ADDRESS]

    monkeypatch.setattr(EgressGuard, "_lookup", staticmethod(lookup))
    monkeypatch.setattr(
        egress.httpx,
        "AsyncClient",
        lambda **kwargs: _REAL_CLIENT(transport=httpx.MockTransport(served.answer), **kwargs),
    )
    return served

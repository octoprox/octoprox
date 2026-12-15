# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""How the listener tells a client no: the failure is described once, and each front end words it its own way.

An HTTP client gets a status line and a body, a SOCKS5 client one reply code; a tunnel device is told nothing
(``TunnelAnswer`` in api.tunnel.transparent). The failure log keeps the status and the message either way.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import TYPE_CHECKING

from api.core.error_response import reason_phrase
from api.core.socks5 import Rep, rep_for, reply

if TYPE_CHECKING:
    from api.core.failure_log import RequestFailure


class ClientAnswer(ABC):
    """Tells one client its request was refused, in the words of the front end it came in on; the caller then closes.

    Args:
        writer: The client's connection.
    """

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer

    @abstractmethod
    async def refuse(
        self,
        failure: RequestFailure,
        phrase: str,
        *,
        message: str | None = None,
        extra_headers: Sequence[str] = (),
    ) -> None:
        """Tell the client its request failed as ``failure`` says: the reason ``phrase``, ``message`` (else the failure's own) and ``extra_headers`` word it in HTTP."""

    async def write(self, data: bytes) -> None:
        """Send ``data`` unless the client is gone: a client that left has nothing to be told."""
        try:
            if self.writer.is_closing():
                return
            self.writer.write(data)
            await self.writer.drain()
        except (ConnectionError, BrokenPipeError, OSError):
            pass


class HttpAnswer(ClientAnswer):
    """An HTTP proxy client's: an error response whose reason phrase repeats the message.

    A client library that fails a CONNECT shows its caller the status line, not the body.
    """

    async def refuse(
        self,
        failure: RequestFailure,
        phrase: str,
        *,
        message: str | None = None,
        extra_headers: Sequence[str] = (),
    ) -> None:
        await self.send(
            failure.status, phrase, failure.message if message is None else message, extra_headers
        )

    async def challenge(self) -> None:
        """The 407 a client without a project's valid credentials gets."""
        await self.send(
            407,
            "Proxy Authentication Required",
            "Valid project credentials required in Proxy-Authorization header",
            ['Proxy-Authenticate: Basic realm="Proxy"'],
        )

    async def send(
        self, status: int, phrase: str, body: str = "", extra_headers: Sequence[str] = ()
    ) -> None:
        """An error response: ``status`` with ``phrase`` and the body folded into its reason, then ``extra_headers`` and the body."""
        body_bytes = body.encode("utf-8")
        headers = [
            f"HTTP/1.1 {status} {reason_phrase(phrase, body)}",
            f"Content-Length: {len(body_bytes)}",
            *extra_headers,
        ]
        await self.write(("\r\n".join(headers) + "\r\n\r\n").encode() + body_bytes)


class Socks5Answer(ClientAnswer):
    """A SOCKS5 client's: one reply code (:func:`~api.core.socks5.rep_for`) and no text."""

    async def refuse(
        self,
        failure: RequestFailure,
        phrase: str,
        *,
        message: str | None = None,
        extra_headers: Sequence[str] = (),
    ) -> None:
        await self.send(rep_for(failure))

    async def send(self, rep: Rep) -> None:
        """Reply ``rep`` to the client's request, binding nothing."""
        await self.write(reply(rep))

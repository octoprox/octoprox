# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The echo over HTTP/3 through a vendor's SOCKS5 UDP relay, so a gateway checks the exit its clients' QUIC leaves from.

QUIC is driven by hand (aioquic's sans-IO connection). Every datagram goes to the relay under a SOCKS5 header naming the
echo's HTTP/3 authority, which the vendor resolves as it resolves a TCP echo's host; every datagram from the relay is
read, its header stripped, as if it came from that authority. Only the relay's IP is checked on the way in: a vendor may
answer from another port. The answer comes back as an ``httpx.Response``, so it is extracted and judged as a TCP echo's.

aioquic 1.9.3 loads certifi's bundle on every handshake (about 3 ms) and takes no store built once, so each echo pays it.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from enum import StrEnum
from typing import TYPE_CHECKING, cast

import httpx
from aioquic.h3.connection import H3_ALPN, H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived, ResetReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from aioquic.quic.events import ConnectionTerminated, HandshakeCompleted

from api.core import socks5

if TYPE_CHECKING:
    from aioquic.h3.events import H3Event

    from api.core.vendor_udp import VendorAssociation


class RelayEchoOutcome(StrEnum):
    """How an echo through a vendor's relay ended, as the client counts it."""

    # A 200 answer.
    OK = "ok"
    # Any other answer.
    ERROR_STATUS = "error_status"
    # The connection ended before its handshake completed: the echo's certificate, or no HTTP/3 there.
    HANDSHAKE_FAILED = "handshake_failed"
    # The connection or the request's stream ended before the answer did.
    FAILED = "failed"
    # Nothing, or not all of the answer, came back in time.
    TIMEOUT = "timeout"


class RelayEchoClient:
    """GETs over HTTP/3 through vendors' UDP relays, one QUIC connection each, counted by outcome.

    Args:
        cadata: PEM certificates to trust instead of certifi's, as tests need; None verifies as every echo client does.
    """

    def __init__(self, *, cadata: bytes | None = None) -> None:
        self._cadata = cadata
        self.outcomes: Counter[RelayEchoOutcome] = Counter()

    async def get(
        self, vendor: VendorAssociation, url: str, authority: tuple[str, int], timeout: float
    ) -> httpx.Response:
        """``GET url`` from ``authority``, the host and UDP port its origin speaks HTTP/3 at, through ``vendor``'s relay.

        Raises:
            TimeoutError: no whole answer within ``timeout`` seconds.
            httpx.ConnectError: the handshake failed.
            httpx.RemoteProtocolError: the connection or the stream ended before the answer did.
            OSError: no UDP socket could be made.
        """
        request = httpx.Request("GET", url)
        exchange = _Exchange(
            self._configuration(request.url.host), request, authority, vendor.relay
        )
        wildcard = "::" if ":" in vendor.relay[0] else "0.0.0.0"
        try:
            async with asyncio.timeout(timeout):
                await asyncio.get_running_loop().create_datagram_endpoint(
                    lambda: exchange, local_addr=(wildcard, 0)
                )
                response = await exchange.answer
        except TimeoutError:
            self.outcomes[RelayEchoOutcome.TIMEOUT] += 1
            raise TimeoutError(
                f"No answer from the HTTP/3 echo through the vendor's UDP relay within {timeout:g} seconds"
            ) from None
        except httpx.ConnectError:
            self.outcomes[RelayEchoOutcome.HANDSHAKE_FAILED] += 1
            raise
        except (httpx.RemoteProtocolError, OSError):
            self.outcomes[RelayEchoOutcome.FAILED] += 1
            raise
        finally:
            exchange.close()
        self.outcomes[
            RelayEchoOutcome.OK if response.status_code == 200 else RelayEchoOutcome.ERROR_STATUS
        ] += 1
        return response

    def counts(self) -> dict[str, int]:
        """Echoes since the client was made, by outcome, every outcome named."""
        return {outcome.value: self.outcomes[outcome] for outcome in RelayEchoOutcome}

    def _configuration(self, server_name: str) -> QuicConfiguration:
        """A client's configuration verifying the echo as ``server_name``; it never moves to an address the echo prefers,
        since every datagram goes to the relay."""
        configuration = QuicConfiguration(
            is_client=True,
            alpn_protocols=H3_ALPN,
            server_name=server_name,
            migrate_to_preferred_address=False,
        )
        if self._cadata is not None:
            configuration.load_verify_locations(cadata=self._cadata)
        return configuration


class _Exchange(asyncio.DatagramProtocol):
    """One GET on one QUIC connection through the relay: the datagram endpoint's protocol, which drives the connection."""

    def __init__(
        self,
        configuration: QuicConfiguration,
        request: httpx.Request,
        authority: tuple[str, int],
        relay: tuple[str, int],
    ) -> None:
        self._loop = asyncio.get_running_loop()
        self._quic = QuicConnection(configuration=configuration)
        self._http = H3Connection(self._quic)
        self._request = request
        # The address the connection knows its peer by: every datagram from the relay is handed over as from it.
        self._peer = authority
        self._header = socks5.udp_header(*authority)
        self._relay = relay
        self.answer: asyncio.Future[httpx.Response] = self._loop.create_future()
        self._transport: asyncio.DatagramTransport | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._timer_at: float | None = None
        self._stream_id = -1
        self._handshake_completed = False
        self._status: int | None = None
        self._headers: list[tuple[bytes, bytes]] = []
        self._body = bytearray()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Start the handshake with the request queued behind it: aioquic sends it once the keys allow."""
        self._transport = cast(asyncio.DatagramTransport, transport)
        self._quic.connect(self._peer, now=self._loop.time())
        self._stream_id = self._quic.get_next_available_stream_id()
        url = self._request.url
        self._http.send_headers(
            self._stream_id,
            [
                (b":method", b"GET"),
                (b":scheme", b"https"),
                (b":authority", self._request.headers["host"].encode()),
                (b":path", url.raw_path),
            ],
            end_stream=True,
        )
        self._transmit()

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if addr[0] != self._relay[0]:
            return
        length = socks5.header_length(data)
        if length is None or data[0] or data[1] or data[2]:
            return
        self._quic.receive_datagram(data[length:], self._peer, now=self._loop.time())
        self._process()

    def close(self) -> None:
        """Close the connection, telling the echo, then the socket; a second call does nothing."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        transport, self._transport = self._transport, None
        if transport is None:
            return
        self._quic.close()
        for data, _peer in self._quic.datagrams_to_send(now=self._loop.time()):
            transport.sendto(self._header + data, self._relay)
        transport.close()

    def _handle_timer(self) -> None:
        self._timer = None
        self._quic.handle_timer(now=self._loop.time())
        self._process()

    def _process(self) -> None:
        """Read what the connection has for HTTP/3, then send what it has to send."""
        while (event := self._quic.next_event()) is not None:
            if isinstance(event, HandshakeCompleted):
                self._handshake_completed = True
            elif isinstance(event, ConnectionTerminated):
                reason = event.reason_phrase or f"error {event.error_code:#x}"
                if self._handshake_completed:
                    self._fail(
                        httpx.RemoteProtocolError(
                            f"The HTTP/3 echo closed the connection: {reason}"
                        )
                    )
                else:
                    self._fail(
                        httpx.ConnectError(f"The HTTP/3 handshake with the echo failed: {reason}")
                    )
            for http_event in self._http.handle_event(event):
                self._read(http_event)
        self._transmit()

    def _read(self, event: H3Event) -> None:
        """Take one HTTP/3 event of the request's stream into the answer."""
        if isinstance(event, HeadersReceived) and event.stream_id == self._stream_id:
            if self._status is None:
                fields = [
                    (name, value) for name, value in event.headers if not name.startswith(b":")
                ]
                status = dict(event.headers).get(b":status", b"")
                if not status.isdigit():
                    self._fail(
                        httpx.RemoteProtocolError("The HTTP/3 echo answered without a status")
                    )
                    return
                self._status, self._headers = int(status), fields
            ended = event.stream_ended
        elif isinstance(event, DataReceived) and event.stream_id == self._stream_id:
            self._body.extend(event.data)
            ended = event.stream_ended
        elif isinstance(event, ResetReceived) and event.stream_id == self._stream_id:
            self._fail(
                httpx.RemoteProtocolError(
                    f"The HTTP/3 echo reset the request (error {event.error_code:#x})"
                )
            )
            return
        else:
            return
        if ended and self._status is not None and not self.answer.done():
            self.answer.set_result(
                httpx.Response(
                    self._status,
                    headers=self._headers,
                    content=bytes(self._body),
                    request=self._request,
                    extensions={"http_version": b"HTTP/3"},
                )
            )

    def _fail(self, error: httpx.HTTPError) -> None:
        if not self.answer.done():
            self.answer.set_exception(error)

    def _transmit(self) -> None:
        """Send the connection's datagrams to the relay under the authority's header, and set its timer."""
        transport = self._transport
        if transport is None:
            return
        for data, _peer in self._quic.datagrams_to_send(now=self._loop.time()):
            transport.sendto(self._header + data, self._relay)
        timer_at = self._quic.get_timer()
        if self._timer is not None and self._timer_at != timer_at:
            self._timer.cancel()
            self._timer = None
        if self._timer is None and timer_at is not None:
            self._timer = self._loop.call_at(timer_at, self._handle_timer)
        self._timer_at = timer_at

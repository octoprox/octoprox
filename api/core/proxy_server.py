# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The gateway's proxy listener: authenticate the client, route, verify the exit, relay.

It routes on the gateway's snapshot alone, never Postgres; what it learns of each request leaves as in-process signals.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import hmac
from collections.abc import Callable, Sequence
from functools import partial
from typing import TYPE_CHECKING, cast

import structlog
from python_socks import ProxyConnectionError, ProxyError
from python_socks.async_.asyncio import Proxy as SocksProxy

from api.core import socks5
from api.core.client_answer import ClientAnswer, HttpAnswer, Socks5Answer
from api.core.domain_filter import is_domain_allowed
from api.core.error_response import (
    BANDWIDTH_LIMIT_PROXY_STATUS,
    exits_avoided_proxy_status,
    proxy_status,
    refusal_message,
    upstream_proxy_status,
)
from api.core.failure_log import (
    RequestFailure,
    RequestInfo,
    build_failure,
    classify_upstream_error,
    set_request_info,
    socks_reply,
)
from api.core.http_tunnel import UpstreamRefusalError, open_http_tunnel
from api.core.keepalive import set_keepalive
from api.core.logging import RareWarning, error_text
from api.core.signals import request_completed, request_failed, request_rejected
from api.core.stats import HOST_HTTP3, FailureKind
from api.core.timing import RequestTimer, Step
from api.core.udp_relay import (
    AssociateRefusal,
    AssociationEnd,
    RelayOffError,
    RelayUnavailableError,
    SiteCounts,
    UdpRelayOff,
)
from api.core.username_params import AuthResult, parse_username_params
from api.core.vendor_udp import VendorAssociation, open_udp_association
from api.geo.verifier import RELAY_ECHO_SECONDS, ExitDecision
from api.models.project import MitmMode, Project
from api.models.proxy import Proxy, ProxyProtocol
from api.tunnel.sniff import peek, sniff, take_buffered

if TYPE_CHECKING:
    from api.core.mitm import MitmHandler
    from api.core.traffic_limiter import TrafficMeter
    from api.core.udp_relay import BaseUdpRelay, UdpAssociation, VendorOpener
    from api.gateway.metering import RequestMetering
    from api.gateway.tag_notes import TagNotes
    from api.geo.verifier import ExitVerifier
    from api.models.connector import RoutingConfig
    from api.models.location import LocationTarget
    from api.routing.router import Router
    from api.routing.snapshot import RoutingSnapshot

logger = structlog.get_logger()

# Bytes read per chunk on each leg of a relay: a busy tunnel moves in a few
# reads per round trip, and an idle connection holds little memory.
BUFFER_SIZE = 65536

# How long closing a connection may wait for its last buffered bytes to
# leave, in seconds. A peer that stopped reading never takes them; past this
# the connection is aborted, so the peer cannot hold its handler, and with it
# the gateway's shutdown, for as long as it stays silent.
CLOSE_TIMEOUT_SECONDS = 5.0

# How many new connections may wait for the listener to accept them. A fleet
# of clients scaling up opens thousands a second, and a busy event loop
# accepts between turns: asyncio's default of 100 fills, and the kernel drops
# the rest before the gateway sees them. Linux caps it at net.core.somaxconn,
# 4096 by default since 5.4.
LISTEN_BACKLOG = 4096

# TCP keepalive and, on Linux, a user timeout on every leg the gateway relays
# itself (the curl_cffi and rnet MITM engines open their own upstream
# connections): an idle leg is probed after KEEPALIVE_IDLE_SECONDS, every
# KEEPALIVE_INTERVAL_SECONDS, and given up once nothing on it has been
# acknowledged for USER_TIMEOUT_MS, whether probes, data or a close (without
# a user timeout, after KEEPALIVE_PROBES unanswered probes). So a peer that
# vanished without a FIN or RST ends its relay in about five minutes, up to
# about ten when the other side sends or closes just before then, rather
# than never or after the 15 minutes the kernel's retransmissions take, and
# releases its in-flight count, which least_used routes on. A live peer that
# stops reading is cut after five minutes too, and so can be one that reads
# only a trickle (about 1 KB/s) for longer than that. A live idle tunnel
# stays open, and its probes keep middleboxes that drop idle flows (an AWS
# NLB after 350 s) from dropping it. docs/architecture.md (Connections) has
# the details.
KEEPALIVE_IDLE_SECONDS = 60
KEEPALIVE_INTERVAL_SECONDS = 15
KEEPALIVE_PROBES = 4
USER_TIMEOUT_MS = 300_000

# Reason phrases for the statuses a traffic limit can answer with.
TRAFFIC_LIMIT_REASONS = {429: "Too Many Requests", 509: "Bandwidth Limit Exceeded"}
# RFC 9209 Proxy-Status header: the same signal whichever status is configured.
TRAFFIC_LIMIT_PROXY_STATUS = f"Proxy-Status: {BANDWIDTH_LIMIT_PROXY_STATUS}"

# The headers naming a request's exit, for projects that ask for them
# (``exit_headers``); the upstream's own are dropped so these can be trusted.
EXIT_HEADER_PREFIX = "x-octoprox-"

# What a tunnel direction calls per chunk; False means stop the transfer.
_ByteCounter = Callable[[int], bool] | None

# The first byte of a SOCKS5 greeting, its version, which starts no HTTP request line: the proxy port serves both.
SOCKS5_FIRST_BYTE = bytes((socks5.VERSION,))
# The reply that tells a SOCKS5 client its CONNECT is up; it binds nothing the client needs.
SOCKS5_SUCCEEDED = socks5.reply(socks5.Rep.SUCCEEDED)

# How long a UDP ASSOCIATE may take from its request to the reply, in seconds: under the 10 s a client may give dialling,
# auth and the reply before it stays on HTTP/2.
ASSOCIATE_SETUP_SECONDS = 8.0
# Of that budget, what a location check through a TCP echo leaves for the vendor association after it.
VENDOR_ASSOCIATE_RESERVE_SECONDS = 3.0
# What a UDP ASSOCIATE whose setup outlived its budget is logged with.
_ASSOCIATE_TIMEOUT_MESSAGE = f"The UDP association was not set up within {ASSOCIATE_SETUP_SECONDS:g} seconds"
# Site names a running association keeps a domain-filter verdict for before it starts them over.
_MAX_VERDICTS = 1024

# Headers scoped to a single hop and therefore never relayed (RFC 9110
# section 7.6.1 and section 11.7, plus the legacy Proxy-Connection). The
# request set matters most: Proxy-Authorization carries the client's
# Octoprox project credential, and relaying it leaks that credential to
# the upstream vendor (or, over SOCKS, straight to the origin). For HTTP
# upstreams it also lands as a second Proxy-Authorization header behind
# the one we add for the vendor. Bright Data tolerates the duplicate;
# Oxylabs' HAProxy edge rejects the request with a stock 400 Bad request.
#
# Transfer-Encoding and Trailer are hop-by-hop by the letter of the spec
# but we relay message bodies byte for byte, so they stay.
HOP_BY_HOP_REQUEST_HEADERS = frozenset({
    "connection", "keep-alive", "te", "upgrade",
    "proxy-authorization", "proxy-connection",
})
HOP_BY_HOP_RESPONSE_HEADERS = frozenset({
    "connection", "keep-alive", "upgrade",
    "proxy-authenticate", "proxy-connection",
})
# Names a peer may list in its Connection header that we refuse to drop
# regardless, because they frame the message rather than the hop.
BODY_FRAMING_HEADERS = frozenset({"content-length", "transfer-encoding", "trailer", "host"})

# The method of a request line that is a PROXY protocol header: refused before its headers are read.
PROXY_METHOD = "PROXY"

# RFC 9298 CONNECT-UDP over HTTP/1.1 (section 3.2): a GET whose Upgrade lists this token. Refused rather than
# forwarded, which would send it as a plain GET through a metered exit; the listener carries UDP through SOCKS5 UDP
# ASSOCIATE only.
CONNECT_UDP_TOKEN = "connect-udp"
CONNECT_UDP_MESSAGE = "CONNECT-UDP is not supported"
# RFC 9209's error for a request the proxy denied without contacting the next hop.
CONNECT_UDP_PROXY_STATUS = f"Proxy-Status: {proxy_status('http_request_denied', details=CONNECT_UDP_MESSAGE)}"

# A client's host and port, from a PROXY header or its connection's peer name, which adds flow and scope for IPv6.
type ClientAddress = tuple[str, int] | tuple[str, int, int, int]


class _ClientClosedError(ConnectionError):
    """The client went away before its request body was sent; logged as the client's doing."""


class _ClientStalledError(TimeoutError):
    """The client stopped sending its request body; answered as a timeout, logged as the client's doing."""


class _LineTooLongError(Exception):
    """A request line or header line with no line end within the client stream's limit; answered 400."""


class ProxyServer:
    """The proxy listener: forwards each authenticated client's requests through an upstream the router picks.

    Args:
        router: Authenticates projects and picks each request's upstream.
        meters: Hands each transfer the meter its bytes are counted with.
        host, port: Where to listen (``host``, ``proxy_port``); port 0 binds any free port.
        timeout: Seconds an upstream connect, and each read the listener waits on, may take (``connection_timeout``).
        mitm_handler: Intercepts TLS for projects whose MITM mode is on; None intercepts nothing.
        exit_verifier: Verifies the exit before forwarding; None skips preflight.
        tag_notes: Notes the exit of each request a client tagged, for the exit reports naming the tag; None notes none.
        udp_relay: Relays the datagrams of SOCKS5 UDP ASSOCIATE; None has a relay that is off
            (:class:`~api.core.udp_relay.UdpRelayOff`), answering each as not supported.
    """

    def __init__(
        self,
        router: Router,
        meters: RequestMetering,
        *,
        host: str,
        port: int,
        timeout: float,
        mitm_handler: MitmHandler | None = None,
        exit_verifier: ExitVerifier | None = None,
        tag_notes: TagNotes | None = None,
        udp_relay: BaseUdpRelay | None = None,
    ) -> None:
        self._router = router
        self._meters = meters
        self._mitm_handler = mitm_handler
        self._exit_verifier = exit_verifier
        self._tag_notes = tag_notes
        self._udp_relay = udp_relay if udp_relay is not None else UdpRelayOff()
        self._server: asyncio.Server | None = None
        self._host = host
        self._port = port
        self._timeout = timeout
        self._client_tasks: set[asyncio.Task[None]] = set()
        self._header_while_off = RareWarning(
            "A PROXY protocol header arrived, but proxy.proxy_protocol.enabled is off",
            setting="OCTOPROX_PROXY_PROTOCOL_ENABLED",
        )
        # CONNECT-UDP requests refused since start: how many clients ask for it.
        self.connect_udp_refused = 0

    @property
    def is_listening(self) -> bool:
        """True while the listener socket is accepting client connections."""
        return self._server is not None and self._server.is_serving()

    @property
    def active_connections(self) -> int:
        """Number of client connections currently being served."""
        return len(self._client_tasks)

    @property
    def port(self) -> int:
        """The port actually bound, which differs from the configured one when it was 0."""
        if self._server is not None and self._server.sockets:
            bound: int = self._server.sockets[0].getsockname()[1]
            return bound
        return self._port

    async def start(self) -> None:
        """Start the proxy server."""
        self._server = await asyncio.start_server(
            self._handle_client_wrapper,
            self._host,
            self._port,
            backlog=LISTEN_BACKLOG,
        )
        logger.info(
            "Proxy server started",
            host=self._host,
            port=self._port,
        )

    async def stop(self) -> None:
        """Stop the proxy server gracefully."""
        if self._server:
            # Stop accepting new connections
            self._server.close()
            await self._cancel_client_tasks()
            await self._server.wait_closed()
            logger.info("Proxy server stopped")

    async def _cancel_client_tasks(self) -> None:
        """Cancel every connection in flight and wait for the handlers to finish.

        Done before ``wait_closed``, which since Python 3.12.1 waits for every
        accepted connection to finish: an open tunnel would otherwise hold
        shutdown until the client went away on its own.
        """
        if not self._client_tasks:
            return
        logger.info("Cancelling active client connections", count=len(self._client_tasks))
        for task in self._client_tasks:
            task.cancel()
        await asyncio.gather(*self._client_tasks, return_exceptions=True)
        self._client_tasks.clear()

    async def _handle_client_wrapper(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        """Wrapper to track client handler tasks; every accepted connection is kept alive (``keep_alive``)."""
        task = asyncio.current_task()
        if task:
            self._client_tasks.add(task)
        try:
            keep_alive(client_writer)
            await self._handle_client(client_reader, client_writer)
        finally:
            if task:
                self._client_tasks.discard(task)

    async def _get_upstream_proxy(
        self,
        project_id: str,
        session_id: str | None = None,
        target_host: str | None = None,
        location: LocationTarget | None = None,
        pinned_proxy_id: str | None = None,
    ) -> Proxy | None:
        """Select an upstream proxy from the authenticated project's pool.

        Every request is authenticated against a project before it gets here
        (see _handle_client), so selection is always project-scoped and uses
        that project's routing strategy.

        Args:
            project_id: The authenticated project.
            session_id: The client's explicit -sessid- value: the routing key
                for sticky routing and the seed of a dynamic-sessions vendor
                session. Only an explicit -sessid- is a session: without one
                the request has no key, sticky routes it like random, and
                nothing is pinned to the client's address, which behind a NAT
                or load balancer is everyone's address.
            target_host: If provided, only consider proxies from connectors
                whose domain routing config allows this host.
            location: If provided, only consider proxies that serve this
                place (from the -cc-, -st- and -city- username suffixes).
            pinned_proxy_id: If provided (the -prxy- suffix), only this
                proxy, and nothing else when it cannot serve the request.

        Returns:
            Selected proxy or None if no healthy proxies available.
        """
        return await self._router.select_proxy_for_project(
            project_id, session_id, target_host, location, pinned_proxy_id=pinned_proxy_id
        )

    def _authenticate_project(self, headers: dict[str, str]) -> AuthResult | None:
        """Authenticate a client request using Proxy-Authorization header.

        Expects HTTP Basic Auth in the Proxy-Authorization header with
        project username and password. The username may carry routing
        parameters as suffixes, in any order:
        <username>[-sessid-<session_id>][-cc-<country>][-st-<state>][-city-<city>][-prxy-<proxy_id>]

        Args:
            headers: Request headers (lowercase keys)

        Returns:
            AuthResult with authenticated Project and optional sessid,
            location and pinned proxy, or None if authentication fails.
        """
        auth_header = headers.get("proxy-authorization", "")
        if not auth_header:
            return None

        # Parse Basic auth
        if not auth_header.lower().startswith("basic "):
            return None

        try:
            encoded_credentials = auth_header[6:]  # Remove "Basic " prefix
            decoded = base64.b64decode(encoded_credentials).decode("utf-8")
            if ":" not in decoded:
                return None
            username, password = decoded.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            return None
        return self._authenticate(username, password)

    def _authenticate(self, username: str, password: str) -> AuthResult | None:
        """The project these credentials are, with the routing parameters the username carries; None when they are no project's.

        Either front end's: the HTTP proxy's Basic credentials and SOCKS5's RFC 1929 ones are checked alike.
        """
        # Parse routing parameters (sessid, location, pinned proxy) from username
        params = parse_username_params(username)
        real_username = params.username

        # Look up project by the real username (without parameter suffixes)
        project = self._router.get_project_by_username(real_username)
        if not project:
            logger.debug("Project not found for username", username=real_username)
            return None

        # Project passwords are stored as given; compared in constant time.
        if not hmac.compare_digest(project.password.encode(), password.encode()):
            logger.debug("Invalid password for project", project_id=project.id)
            return None

        return AuthResult(
            project=project,
            sessid=params.sessid,
            location=params.location,
            location_error=params.location_error,
            proxy_id=params.proxy_id,
            tag=params.tag,
        )

    @staticmethod
    def _no_proxy_message(
        location: LocationTarget | None,
        pinned_proxy_id: str | None = None,
        reserved_by: Sequence[str] = (),
        *,
        udp: bool = False,
    ) -> str:
        """Human-readable 502 body when no upstream proxy matched the request, naming the connectors its country is reserved for."""
        if udp:
            wanted = f"HTTP/3 (UDP) in {location.describe()}" if location else "HTTP/3 (UDP)"
        else:
            wanted = f"{location.describe()} and this domain" if location else "this domain"
        if pinned_proxy_id is not None:
            message = f"Proxy {pinned_proxy_id} is not available for {wanted}"
        else:
            message = f"No upstream proxy available for {wanted}"
        if location and reserved_by:
            message += f": {location.country} is reserved for {', '.join(reserved_by)}"
        return message

    async def _reject_no_proxy(
        self,
        answer: ClientAnswer,
        project_id: str,
        target_host: str | None,
        session_id: str | None,
        location: LocationTarget | None,
        pinned_proxy_id: str | None = None,
        *,
        udp: bool = False,
    ) -> None:
        """Answer a request no proxy could serve, saying why.

        Quarantine (every proxy resting) is a 429 to retry later. A traffic
        limit (every connector that could serve the request is over its
        period's bytes) is the connector's configured status, 509 by
        default, with a Proxy-Status header naming the error whichever
        status was chosen. Exit reputation keeping every exit that could
        serve it away from its site is a 502 with a Proxy-Status header
        naming the site. Anything else is a 502: nothing is configured for
        this request. A UDP association (``udp``) is asked about the
        connectors that take UDP, and counts as no demand.
        """
        demand = not udp
        if await self._router.are_all_proxies_quarantined(
            project_id, target_host, session_id, location, pinned_proxy_id=pinned_proxy_id, udp=udp
        ):
            if pinned_proxy_id is not None:
                message = f"Proxy {pinned_proxy_id} is temporarily rate-limited. Retry later."
            else:
                message = "All proxies are temporarily rate-limited. Retry later."
            await self._refuse(
                answer, project_id, FailureKind.ALL_PROXIES_QUARANTINED, 429, "Too Many Requests", message,
                demand=demand,
            )
            return
        limit_status = self._router.traffic_limit_status(
            project_id, target_host, location, pinned_proxy_id=pinned_proxy_id, udp=udp
        )
        if limit_status is not None:
            if pinned_proxy_id is not None:
                message = f"The connector of proxy {pinned_proxy_id} has reached its traffic limit."
            else:
                message = "Every connector that could serve this request has reached its traffic limit."
            await self._refuse(
                answer, project_id, FailureKind.TRAFFIC_LIMIT_EXCEEDED, limit_status,
                TRAFFIC_LIMIT_REASONS.get(limit_status, "Bandwidth Limit Exceeded"), message,
                extra_headers=[TRAFFIC_LIMIT_PROXY_STATUS], demand=demand,
            )
            return
        avoided = await self._router.avoided_site(
            project_id, target_host, session_id, location, pinned_proxy_id=pinned_proxy_id, udp=udp
        )
        if avoided is not None:
            site = avoided.site
            if pinned_proxy_id is not None:
                message = f"Proxy {pinned_proxy_id} is avoided for {site}"
            elif avoided.session_exit is not None:
                # The session is held to its exit rather than moved: a new session would be served.
                message = f"Exit {avoided.session_exit} of this session is avoided for {site}"
            else:
                message = f"Every eligible exit is avoided for {site}"
            await self._refuse(
                answer, project_id, FailureKind.EXITS_AVOIDED, 502, "Bad Gateway", message,
                extra_headers=[f"Proxy-Status: {exits_avoided_proxy_status(site)}"], demand=demand,
            )
            return
        message = self._no_proxy_message(
            location, pinned_proxy_id, self._router.reserved_by(project_id, target_host, location), udp=udp
        )
        await self._refuse(
            answer, project_id, FailureKind.NO_PROXY_AVAILABLE, 502, "Bad Gateway", message, demand=demand
        )

    async def _refuse_invalid_location(
        self, answer: ClientAnswer, project_id: str, message: str, *, demand: bool = True
    ) -> None:
        """Refuse a request naming a state or city without a country: nothing could serve it faithfully, and routing it anywhere would be a silent widening."""
        await self._refuse(answer, project_id, FailureKind.INVALID_LOCATION, 400, "Bad Request", message, demand=demand)

    async def _refuse(
        self,
        answer: ClientAnswer,
        project_id: str,
        kind: FailureKind,
        status: int,
        phrase: str,
        message: str,
        *,
        extra_headers: Sequence[str] = (),
        timer: RequestTimer | None = None,
        demand: bool = True,
    ) -> None:
        """Refuse a request before any proxy was used: answer it, count the rejection under its kind, and log it.

        ``timer`` gives the failure its latency and step; without ``demand`` (a UDP association) the rejection is no
        demand on the pool.
        """
        failure = build_failure(project_id, kind, status, message, timer=timer)
        await answer.refuse(failure, phrase, message=message, extra_headers=extra_headers)
        await request_rejected.send_async(self, project_id=project_id, reason=kind.value, demand=demand)
        await self._publish_failure(failure)

    async def _publish_failure(self, failure: RequestFailure) -> None:
        """Hand a failure to the project's failure log."""
        await request_failed.send_async(self, failure=failure)

    def _upstream_failure(
        self, exc: BaseException, project_id: str, proxy: Proxy, timer: RequestTimer, status: int
    ) -> RequestFailure:
        """Describe a request whose upstream leg failed with ``exc`` and was answered ``status``, in the timer's step."""
        if isinstance(exc, _ClientClosedError | _ClientStalledError):
            kind, upstream_status = FailureKind.CLIENT_CLOSED, None
        else:
            kind, upstream_status = classify_upstream_error(exc, proxy)
        upstream_message = exc.vendor_message if isinstance(exc, UpstreamRefusalError) else None
        message = str(exc)
        if not message:
            if kind is FailureKind.UPSTREAM_TIMEOUT:
                message = f"No answer from the upstream proxy within {self._timeout:g} seconds"
            else:
                message = type(exc).__name__
        return build_failure(
            project_id, kind, status, message,
            proxy=proxy, exc=exc, timer=timer,
            upstream_status=upstream_status, upstream_message=upstream_message,
            upstream_reply=socks_reply(exc, proxy) if kind is FailureKind.UPSTREAM_REJECTED else None,
        )

    async def _send_upstream_error(
        self, answer: ClientAnswer, failure: RequestFailure, phrase: str, message: str | None = None
    ) -> None:
        """Answer a request whose upstream leg failed, naming the failure in a Proxy-Status header.

        The client is told ``message``, or else the failure's own text, which
        build_failure has scrubbed of the upstream's credentials. A client
        that stalled is told its own doing, not the upstream's. A vendor's
        refusal is worded as one, so "429 Too Many Requests" under a 502
        reads as the vendor's answer, not ours, followed by what the vendor
        said about it.
        """
        if message is None or failure.kind is FailureKind.CLIENT_CLOSED:
            message = failure.message
        if failure.kind is FailureKind.UPSTREAM_REJECTED:
            message = refusal_message(message, failure.upstream_message)
        status = upstream_proxy_status(failure)
        await answer.refuse(failure, phrase, message=message, extra_headers=[f"Proxy-Status: {status}"] if status else ())

    def _interrupted_failure(self, project_id: str, proxy: Proxy, timer: RequestTimer) -> RequestFailure:
        """A request cancelled before it got going: the server was shutting down."""
        return build_failure(
            project_id, FailureKind.INTERRUPTED, 502, "Octoprox stopped while the request was being set up",
            proxy=proxy, timer=timer,
        )

    async def _verify_exit(
        self,
        project: Project,
        proxy: Proxy,
        session_id: str | None,
        location: LocationTarget | None,
        target_host: str | None,
        answer: ClientAnswer,
        peer_id: str | None = None,
        *,
        timer: RequestTimer,
        pinned_proxy_id: str | None = None,
        attempts: int | None = None,
        echo_timeout: float | None = None,
        demand: bool = True,
    ) -> ExitDecision | None:
        """Hand the selected upstream to preflight; the decision to forward on, None when the request was answered here.

        A refusal, or the upstream failing the echo, is one failed request however many proxies preflight tried. The
        upstream's failure is answered and counted as its own connection's would be, against that proxy, with the
        latency ``timer`` measured, as a forwarded request's. The timer is in ``Step.PREFLIGHT`` only while one runs.
        ``attempts`` and ``echo_timeout`` are the verifier's; ``demand`` the completion's.
        """
        if self._exit_verifier is None or not self._exit_verifier.applies(project, location, proxy):
            return ExitDecision(proxy)
        timer.enter(Step.PREFLIGHT)
        decision = await self._exit_verifier.verify(
            project, proxy,
            session_id=session_id, location=location, target_host=target_host, pinned_proxy_id=pinned_proxy_id,
            attempts=attempts, echo_timeout=echo_timeout,
        )
        if not decision.refuses:
            return decision
        latency_ms = timer.stop()
        failure = await self._refuse_exit(answer, project.id, decision, timer)
        await request_completed.send_async(
            self,
            # The proxy whose echo decided it, a replacement preflight moved to among them.
            proxy_id=decision.proxy.id,
            project_id=project.id,
            success=False,
            latency_ms=latency_ms,
            steps=timer.steps,
            bytes_sent=0,
            bytes_received=0,
            peer_id=peer_id,
            target_host=target_host,
            location=location,
            demand=demand,
        )
        await self._publish_failure(failure)
        return None

    async def _refuse_exit(
        self, answer: ClientAnswer, project_id: str, decision: ExitDecision, timer: RequestTimer
    ) -> RequestFailure:
        """Answer a request its exit check refused, or whose upstream failed the echo, against the proxy whose echo
        decided it; its failure, which the caller's completion counts (not also as a rejection)."""
        proxy = decision.proxy
        error = decision.upstream_error
        if error is not None:
            status, phrase, message = _upstream_answer(error)
            failure = self._upstream_failure(error, project_id, proxy, timer, status)
            await self._send_upstream_error(answer, failure, phrase, message)
            return failure
        message = decision.rejection or "Exit location mismatch"
        failure = build_failure(project_id, FailureKind.PREFLIGHT_MISMATCH, 502, message, proxy=proxy, timer=timer)
        await answer.refuse(failure, "Bad Gateway", message=message)
        return failure

    @staticmethod
    def _exit_headers(project: Project, decision: ExitDecision) -> bytes:
        """The header lines naming the exit ``decision`` forwards through; none unless the project asked for them.

        The proxy row and its connector always, and the exit IP where Octoprox knows it (:meth:`ExitDecision.known_exit`).
        """
        if not project.exit_headers:
            return b""
        lines = [f"X-Octoprox-Proxy-Id: {decision.proxy.id}", f"X-Octoprox-Connector-Id: {decision.proxy.connector_id}"]
        exit_ip = decision.known_exit()
        if exit_ip is not None:
            lines.append(f"X-Octoprox-Exit-Ip: {exit_ip.ip}")
            lines.append(f"X-Octoprox-Exit-Source: {exit_ip.source.value}")
            if exit_ip.checked_at is not None:
                lines.append(f"X-Octoprox-Exit-Checked-At: {exit_ip.checked_at:%Y-%m-%dT%H:%M:%SZ}")
        return "".join(f"{line}\r\n" for line in lines).encode()

    async def _connect_via_proxy(
        self,
        proxy: Proxy,
        target_host: str,
        target_port: int,
        timer: RequestTimer,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to target through upstream proxy.

        An HTTP upstream gets Octoprox's own CONNECT, which keeps what the
        vendor says when it refuses; python-socks handles SOCKS4 and SOCKS5.

        Args:
            proxy: The upstream proxy to connect through
            target_host: Destination hostname or IP
            target_port: Destination port
            timer: the request's, moved to ``Step.CONNECT`` and then ``Step.HANDSHAKE``; straight to the handshake on
                SOCKS, whose connection and handshake are one call

        Returns:
            Tuple of (reader, writer) with tunnel established

        Raises:
            ConnectionError: If connection or handshake fails
            TimeoutError: If connection times out
        """
        # The target name travels to the proxy unresolved on every protocol:
        # SOCKS5 and HTTP CONNECT carry names natively, and rdns makes SOCKS4
        # use its 4a form instead of resolving here, so no path looks a
        # target up on this host.
        if proxy.protocol is ProxyProtocol.HTTP:
            timer.enter(Step.CONNECT)
            return await asyncio.wait_for(
                open_http_tunnel(
                    proxy.host, proxy.port, proxy.username, proxy.password, target_host, target_port,
                    on_connected=lambda: timer.enter(Step.HANDSHAKE),
                ),
                timeout=self._timeout,
            )
        timer.enter(Step.HANDSHAKE)
        socks_proxy = SocksProxy.from_url(proxy.url, rdns=True)

        # Connect through the proxy - returns a socket with tunnel established
        sock = await asyncio.wait_for(
            socks_proxy.connect(dest_host=target_host, dest_port=target_port),
            timeout=self._timeout,
        )

        # Wrap the socket in asyncio streams
        try:
            reader, writer = await asyncio.open_connection(sock=sock)
        except Exception:
            sock.close()
            raise

        return reader, writer

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        """Handle an incoming client connection."""
        peer = client_addr = client_writer.get_extra_info("peername")

        try:
            resolved = await self._client_address(client_reader, client_writer)
            if resolved is None:
                return
            client_addr = resolved
            # Behind a front end that sent a PROXY protocol header, ``front_addr`` names the front end.
            front = {"front_addr": peer} if client_addr != peer else {}
            logger.debug("New client connection", client_addr=client_addr, **front)
            # SOCKS5 shares the port: its greeting starts with its version byte, which starts no HTTP request line.
            # Peeked, so each front end reads its opening whole; nothing yet (silence or a close) ends the connection.
            first_byte = await peek(client_reader, 1, self._timeout)
            if not first_byte:
                return
            if first_byte == SOCKS5_FIRST_BYTE:
                await self._handle_socks5(client_reader, client_writer, client_addr)
                return

            # Read the first line to determine request type
            first_line = await self._read_head_line(client_reader)

            if not first_line:
                return

            first_line_str = first_line.decode("utf-8", errors="replace").strip()
            parts = first_line_str.split()

            answer = HttpAnswer(client_writer)
            if parts[:1] == [PROXY_METHOD]:
                # Its "headers" would be the client's real request, its credentials included: never read.
                self._stray_proxy_header(client_addr)
                await answer.send(400, "Bad Request")
                return
            if len(parts) < 3:
                await answer.send(400, "Bad Request")
                return

            method, target, version = parts[0], parts[1], parts[2]

            # Read headers
            headers = await self._read_headers(client_reader)

            # Authenticate project using Proxy-Authorization header
            auth_result = self._authenticate_project(headers)
            if not auth_result:
                await answer.challenge()
                return

            project = auth_result.project
            session_id = auth_result.sessid
            location = auth_result.location
            pinned_proxy_id = auth_result.proxy_id
            project_id = project.id
            logger.debug(
                "Authenticated project",
                project_id=project_id,
                project_name=project.name,
                client_addr=client_addr,
                session_id=session_id,
                location=location.key if location else None,
                pinned_proxy_id=pinned_proxy_id,
            )

            # After authentication, so a client without credentials hears the 407 every request gets and only clients
            # of a project count; before routing, so no vendor is ever asked.
            if is_connect_udp(method, headers):
                await self._refuse_connect_udp(answer)
                return

            set_request_info(RequestInfo(
                target=self._target_of(method, target),
                method=method.upper(),
                session_id=session_id,
                location=location.key if location else None,
            ))

            if auth_result.location_error:
                await self._refuse_invalid_location(answer, project_id, auth_result.location_error)
                return

            if method.upper() == "CONNECT":
                await self._handle_connect(
                    client_reader, client_writer, target, headers, project, session_id, location, pinned_proxy_id,
                    tag=auth_result.tag,
                )
            else:
                await self._handle_http(
                    client_reader, client_writer, method, target, version, headers, project,
                    session_id, location, pinned_proxy_id, tag=auth_result.tag,
                )

        except asyncio.CancelledError:
            logger.debug("Client connection cancelled", client_addr=client_addr)
            raise
        except TimeoutError:
            logger.debug("Client connection timeout", client_addr=client_addr)
        except _LineTooLongError:
            # Answered as a malformed request line is: a 400, and nothing for the failure log or the metrics.
            logger.debug("Request line or header line too long", client_addr=client_addr)
            await HttpAnswer(client_writer).send(400, "Bad Request")
        except ConnectionResetError:
            logger.debug("Client connection reset", client_addr=client_addr)
        except OSError as e:
            # ENOTCONN: the client hung up before it was answered, its doing
            # rather than a fault here. Any other socket error still is.
            if e.errno == errno.ENOTCONN:
                logger.debug("Client connection gone", error=str(e), client_addr=client_addr)
            else:
                logger.error("Error handling client", error=str(e), client_addr=client_addr, exc_info=True)
        except Exception as e:
            logger.error("Error handling client", error=str(e), client_addr=client_addr, exc_info=True)
        finally:
            await close_quietly(client_writer)

    async def _client_address(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> ClientAddress | None:
        """Who the connection serves, decided before its first byte is read: here its peer. None closes the connection."""
        peer: ClientAddress | None = client_writer.get_extra_info("peername")
        return peer

    def _stray_proxy_header(self, client_addr: ClientAddress) -> None:
        """A PROXY protocol header where a request line belongs, as a front end sends with the switch off: warned of
        at most once a minute, since every connection through the front end is refused so."""
        self._header_while_off.warn(front_addr=client_addr)

    async def _refuse_connect_udp(self, answer: HttpAnswer) -> None:
        """Answer a CONNECT-UDP request 501 and count it, as a sign of demand; like the listener's other refusals by
        design it leaves no failure-log entry. The caller closes the connection, as after every answer on this port,
        which serves one request per connection."""
        logger.debug("CONNECT-UDP refused")
        self.connect_udp_refused += 1
        await answer.send(
            501, "Not Implemented", CONNECT_UDP_MESSAGE, [CONNECT_UDP_PROXY_STATUS, "Connection: close"]
        )

    async def _handle_socks5(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        client_addr: ClientAddress,
    ) -> None:
        """Serve a client speaking SOCKS5 on the proxy port: greeting, credentials and request, then its command.

        The three share one ``connection_timeout`` deadline, as an HTTP request's head does. The credentials are an
        HTTP client's, routing parameters and all; a refused request is logged as an HTTP client's would be and
        answered with one reply code. BIND, and commands RFC 1928 does not define, are not supported.
        """
        answer = Socks5Answer(client_writer)
        async with asyncio.timeout(self._timeout):
            auth = await self._socks_authenticate(client_reader, answer)
            if auth is None:
                return
            try:
                request = await socks5.Socks5Request.read(client_reader)
            except socks5.Socks5Error as e:
                logger.debug("Unusable SOCKS5 request", error=str(e))
                await answer.send(e.rep)
                return
        logger.debug(
            "Authenticated project",
            project_id=auth.project.id,
            project_name=auth.project.name,
            client_addr=client_addr,
            session_id=auth.sessid,
            location=auth.location.key if auth.location else None,
            pinned_proxy_id=auth.proxy_id,
            socks5_command=request.cmd,
        )
        if request.cmd == socks5.Command.CONNECT:
            await self._socks_connect(client_reader, answer, auth, request)
        elif request.cmd == socks5.Command.UDP_ASSOCIATE:
            await self._associate(client_reader, answer, auth, request, client_addr)
        else:
            await answer.send(socks5.Rep.COMMAND_NOT_SUPPORTED)

    async def _socks_authenticate(
        self, client_reader: asyncio.StreamReader, answer: Socks5Answer
    ) -> AuthResult | None:
        """The SOCKS5 greeting and RFC 1929 sub-negotiation: the client's project, or None once it was turned away.

        A client that offers no username/password auth, or whose credentials are no project's, is told so with no
        failure logged, as for a 407; one that breaks the protocol is closed on.
        """
        try:
            if not await socks5.read_greeting(client_reader):
                await answer.write(socks5.method_reply(socks5.Method.NO_ACCEPTABLE))
                return None
            await answer.write(socks5.method_reply(socks5.Method.USERNAME_PASSWORD))
            username, password = await socks5.read_credentials(client_reader)
        except socks5.Socks5Error as e:
            logger.debug("Unusable SOCKS5 greeting", error=str(e))
            return None
        auth = self._authenticate(username, password)
        await answer.write(socks5.auth_reply(auth is not None))
        return auth

    async def _socks_connect(
        self,
        client_reader: asyncio.StreamReader,
        answer: Socks5Answer,
        auth: AuthResult,
        request: socks5.Socks5Request,
    ) -> None:
        """A SOCKS5 CONNECT: an HTTP CONNECT's route, check and relay, with the success reply once the vendor leg is up.

        Name-based rules see the destination as the client sent it, an address included. On an intercepting project
        an address gets the MITM the name its ClientHello asks for (:meth:`_relay`'s ``sniff_name``).
        """
        location = auth.location
        set_request_info(RequestInfo(
            target=request.target,
            method="CONNECT",
            session_id=auth.sessid,
            location=location.key if location else None,
        ))
        if auth.location_error:
            await self._refuse_invalid_location(answer, auth.project.id, auth.location_error)
            return
        await self._serve_tunnel(
            client_reader, answer, auth.project, request.host, request.port,
            session_id=auth.sessid, location=location, pinned_proxy_id=auth.proxy_id, tag=auth.tag,
            established=lambda _decision: SOCKS5_SUCCEEDED,
            sniff_name=request.by_address,
        )

    async def _associate(
        self,
        client_reader: asyncio.StreamReader,
        answer: Socks5Answer,
        auth: AuthResult,
        request: socks5.Socks5Request,
        client_addr: ClientAddress,
    ) -> None:
        """A SOCKS5 UDP ASSOCIATE: its client-facing socket bound before routing, then set up and relayed until it ends.

        With the relay off it is answered as not supported at once, so the client uses TCP. Refused so, or by design
        (the project intercepts TLS, no connector takes UDP, the session is held to one that does not), or for want of a
        relay port or socket, it is answered and counted only by the relay. None of these has a failure-log entry or a
        rejection; every other refusal is logged as an HTTP client's would be. The client may name the one source port
        its datagrams come from (DST.PORT); 0 takes any port of its address, ``client_addr``'s host.
        """
        relay = self._udp_relay
        try:
            relay.admit()
        except RelayOffError:
            await answer.send(socks5.Rep.COMMAND_NOT_SUPPORTED)
            return
        project, location = auth.project, auth.location
        set_request_info(RequestInfo(
            target="udp",
            method="UDP ASSOCIATE",
            session_id=auth.sessid,
            location=location.key if location else None,
        ))
        if auth.location_error:
            await self._refuse_invalid_location(answer, project.id, auth.location_error, demand=False)
            return
        if project.tls_mitm_mode != MitmMode.OFF:
            # Its rules (a user agent matched or overridden) cannot see inside QUIC.
            await self._refuse_by_design(answer, relay, AssociateRefusal.INTERCEPTING)
            return
        # The association's latency, its setup time, runs from here.
        timer = RequestTimer()
        writer = answer.writer
        local_host = writer.get_extra_info("sockname")[0]
        try:
            association = await relay.associate(local_host, client_addr[0], request.port)
        except RelayUnavailableError:
            # Counted and warned of by the relay.
            await answer.send(socks5.Rep.GENERAL_FAILURE)
            return
        await self._serve_association(client_reader, answer, auth, relay, association, local_host, timer)

    async def _serve_association(
        self,
        client_reader: asyncio.StreamReader,
        answer: Socks5Answer,
        auth: AuthResult,
        relay: BaseUdpRelay,
        association: UdpAssociation,
        local_host: str,
        timer: RequestTimer,
    ) -> None:
        """Set ``association`` up within ``ASSOCIATE_SETUP_SECONDS`` and relay until it ends; it is closed on return.

        Routed to a row that takes UDP, checked, and associated with the vendor in the row's own vendor session, it is
        answered with the address the client sends its datagrams to. While the echo advertises HTTP/3 the check is an
        HTTP/3 echo through the vendor association once it is up, which then carries no client datagrams if the echo
        went out rather than a cached verdict answering, else a TCP echo before it opens. The relay opens a vendor
        association of its own for each other client source port, in the same vendor session. The association is then
        one request: metered from its vendor association on, its latency its setup time, and completed once it ends
        (:class:`~api.core.udp_relay.AssociationEnd`). Only the traffic limit ending it is a failure; the client sees
        its control connection close.
        """
        project, location = auth.project, auth.location
        verifier = self._exit_verifier
        proxy: Proxy | None = None
        meter: TrafficMeter | None = None
        vendor: VendorAssociation | None = None
        open_vendor: VendorOpener | None = None
        failure: RequestFailure | None = None
        success = False
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + ASSOCIATE_SETUP_SECONDS
            try:
                async with asyncio.timeout_at(deadline):
                    proxy = await self._route_association(answer, relay, auth)
                    if proxy is None:
                        return
                    authority = (
                        verifier.h3_authority()
                        if verifier is not None and verifier.applies(project, location, proxy)
                        else None
                    )
                    if verifier is None or authority is None:
                        decision = await self._check_association_exit(project, proxy, auth, answer, timer, deadline)
                        if decision is None:
                            return
                        proxy = decision.proxy
                        meter = self._meters.meter(proxy, project.id)
                        vendor, open_vendor = await self._open_vendor_association(proxy, timer)
                    else:
                        # Its vendor association opens in the vendor session the client session's TCP verdict is on.
                        proxy = await verifier.follow_session(project, proxy, session_id=auth.sessid, location=location)
                        meter = self._meters.meter(proxy, project.id)
                        vendor, open_vendor = await self._open_vendor_association(proxy, timer)
                        timer.enter(Step.PREFLIGHT)
                        decision = await verifier.verify_relay(
                            project, proxy, vendor, authority,
                            session_id=auth.sessid, location=location,
                            timeout=min(RELAY_ECHO_SECONDS, deadline - loop.time()),
                        )
                        if decision.refuses:
                            failure = await self._refuse_exit(answer, project.id, decision, timer)
                            return
                    if self._tag_notes is not None:
                        self._tag_notes.note(project, auth.tag, decision)
                    association.advertised = True
                    await answer.write(
                        socks5.reply(socks5.Rep.SUCCEEDED, relay.advertised(local_host), association.port)
                    )
                    relay.record_setup(timer.stop() / 1000)
                    success = True
            except Exception as e:
                if proxy is None:
                    if not isinstance(e, TimeoutError):
                        raise
                    # The deadline passed while routing (an on-demand group awaited, a slow Redis).
                    await self._refuse(
                        answer, project.id, FailureKind.UPSTREAM_TIMEOUT, 504, "Gateway Timeout",
                        _ASSOCIATE_TIMEOUT_MESSAGE, timer=timer, demand=False,
                    )
                    return
                if meter is None:
                    # Failed before its meter began: completed through one, as every request through a proxy is.
                    meter = self._meters.meter(proxy, project.id)
                failure = await self._association_failed(e, answer, project.id, proxy, timer)
                return
            end = await association.run(
                client_reader, vendor, open_vendor,
                _AssociationRequest(self._router, self._meters, meter, auth, proxy),
                echoed=decision.relay_echoed,
            )
            if end is AssociationEnd.NOT_ALLOWED:
                success = False
                failure = build_failure(
                    project.id, FailureKind.TRAFFIC_LIMIT_EXCEEDED, meter.limit_status,
                    "The connector serving this association has reached its traffic limit.",
                    proxy=proxy, latency_ms=timer.stop(),
                )
        finally:
            # Closed first, so its last counts reach the meter before it is finished.
            association.close()
            if vendor is not None:
                vendor.close()
            if meter is not None and proxy is not None:
                await self._finish_request(
                    meter, proxy, project.id, timer,
                    success=success, failure=failure, location=location, demand=False,
                )

    async def _route_association(self, answer: Socks5Answer, relay: BaseUdpRelay, auth: AuthResult) -> Proxy | None:
        """A row that takes UDP for the association; None once the client was refused.

        A project none of whose connectors takes UDP (none of those reserving its country, when any do), and a session
        held to a connector that does not, are refused by design: the session's TCP exit never moves for its UDP. Any
        other miss is answered and logged as a CONNECT's.
        """
        project_id, session_id, pinned_proxy_id = auth.project.id, auth.sessid, auth.proxy_id
        proxy = await self._router.select_proxy_for_project(
            project_id, session_id, None, auth.location, pinned_proxy_id=pinned_proxy_id, udp=True
        )
        if proxy is not None:
            return proxy
        if not self._router.has_udp_connector(project_id, auth.location):
            await self._refuse_by_design(answer, relay, AssociateRefusal.NO_UDP_CONNECTOR)
        elif pinned_proxy_id is None and await self._router.held_without_udp(project_id, session_id) is not None:
            # Asked first: sticky quarantine would otherwise call the session's own rested row every proxy resting.
            await self._refuse_by_design(answer, relay, AssociateRefusal.HELD_WITHOUT_UDP)
        else:
            await self._reject_no_proxy(answer, project_id, None, session_id, auth.location, pinned_proxy_id, udp=True)
        return None

    @staticmethod
    async def _refuse_by_design(answer: Socks5Answer, relay: BaseUdpRelay, reason: AssociateRefusal) -> None:
        """Refuse an ASSOCIATE nothing could have served, counted under ``reason`` alone: not allowed by ruleset."""
        logger.debug("UDP ASSOCIATE refused", reason=reason.value)
        relay.refuse(reason)
        await answer.send(socks5.Rep.NOT_ALLOWED)

    async def _check_association_exit(
        self,
        project: Project,
        proxy: Proxy,
        auth: AuthResult,
        answer: Socks5Answer,
        timer: RequestTimer,
        deadline: float,
    ) -> ExitDecision | None:
        """The association's location check before its vendor leg, while the echo advertises no HTTP/3: a TCP echo
        through the same vendor session.

        One attempt, which never moves the session but follows a move another request made, sharing the session's
        verdict cache; the echo may take what is left before ``deadline`` (event loop time) but what the vendor
        association needs. None once the client was refused, as for :meth:`_verify_exit`.
        """
        left = deadline - asyncio.get_running_loop().time()
        return await self._verify_exit(
            project, proxy, auth.sessid, auth.location, None, answer,
            timer=timer,
            pinned_proxy_id=auth.proxy_id,
            attempts=1,
            echo_timeout=max(left - VENDOR_ASSOCIATE_RESERVE_SECONDS, 0.0),
            demand=False,
        )

    async def _open_vendor_association(
        self, proxy: Proxy, timer: RequestTimer
    ) -> tuple[VendorAssociation, VendorOpener]:
        """The vendor's UDP association for ``proxy``'s vendor session, on the connector's SOCKS5 port, and what opens
        more of them for the relay: to the endpoint rendered here once, so each reaches the same vendor session and none
        is routed again.

        Raises:
            ValueError: the connector no longer takes UDP, or the vendor username is too long for SOCKS5.
            The errors of :func:`~api.core.vendor_udp.open_udp_association`.
        """
        endpoint = self._router.udp_endpoint(proxy)
        open_vendor = partial(
            open_udp_association, endpoint.host, endpoint.port, endpoint.username, endpoint.password
        )
        timer.enter(Step.CONNECT)
        vendor = await open_vendor(on_connected=lambda: timer.enter(Step.HANDSHAKE))
        return vendor, open_vendor

    async def _association_failed(
        self, error: Exception, answer: Socks5Answer, project_id: str, proxy: Proxy, timer: RequestTimer
    ) -> RequestFailure:
        """Answer an association whose setup failed through ``proxy`` with ``error``; its failure, for the completion.

        The deadline passing is a timeout in the step it passed in. A vendor refusing, out of reach or garbling its
        answer is its answer, as on a CONNECT; anything else is a fault here and keeps its traceback.
        """
        if isinstance(error, TimeoutError):
            error, status, phrase = TimeoutError(_ASSOCIATE_TIMEOUT_MESSAGE), 504, "Gateway Timeout"
        else:
            status, phrase = 502, "Bad Gateway"
            if isinstance(error, ProxyError | ProxyConnectionError | OSError | ValueError):
                logger.debug("UDP ASSOCIATE error", error=str(error))
            else:
                logger.error("UDP ASSOCIATE error", error=str(error), exc_info=True)
        failure = self._upstream_failure(error, project_id, proxy, timer, status)
        await self._send_upstream_error(answer, failure, phrase)
        return failure

    def _target_of(self, method: str, target: str) -> str:
        """host:port of a request line's target, for the failure log; the path and query are left out."""
        if method.upper() == "CONNECT":
            return target
        try:
            host, port, _ = self._parse_http_url(target)
        except ValueError:
            # Unparseable (an IPv6 literal without a port...): keep what
            # precedes the path, never the query or any userinfo.
            host_port = target.split("://", 1)[-1].split("/", 1)[0].split("?", 1)[0]
            return host_port.rpartition("@")[2]
        return f"{host.rpartition('@')[2]}:{port}"

    async def _read_head_line(self, reader: asyncio.StreamReader) -> bytes:
        """One line of a client's request head, its request line or a header line, within ``connection_timeout``.

        Raises:
            _LineTooLongError: no line end within the stream's limit (asyncio's 64 KiB), which readline raises as
                ValueError.
        """
        try:
            return await asyncio.wait_for(reader.readline(), timeout=self._timeout)
        except ValueError as e:
            raise _LineTooLongError from e

    async def _read_headers(self, reader: asyncio.StreamReader) -> dict[str, str]:
        """Read HTTP headers from the stream."""
        headers: dict[str, str] = {}
        while True:
            line = await self._read_head_line(reader)
            if line in (b"\r\n", b"\n", b""):
                break
            line_str = line.decode("utf-8", errors="replace").strip()
            if ":" in line_str:
                key, value = line_str.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        return headers

    @staticmethod
    def _end_to_end_headers(
        headers: dict[str, str], hop_by_hop: frozenset[str]
    ) -> dict[str, str]:
        """Drop the headers that were addressed to the adjacent hop.

        Removes ``hop_by_hop`` plus every name the peer's own Connection
        header lists (RFC 9110 section 7.6.1), except body-framing names.
        Keys are expected lower-cased, as ``_read_headers`` produces them.
        """
        drop = set(hop_by_hop)
        for token in headers.get("connection", "").split(","):
            name = token.strip().lower()
            if name and name not in BODY_FRAMING_HEADERS:
                drop.add(name)
        return {k: v for k, v in headers.items() if k not in drop}

    async def _handle_connect(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        target: str,
        headers: dict[str, str],
        project: Project,
        session_id: str | None = None,
        location: LocationTarget | None = None,
        pinned_proxy_id: str | None = None,
        *,
        tag: str | None = None,
    ) -> None:
        """Handle HTTPS CONNECT tunneling."""
        # Parse target host:port before proxy selection (needed for domain filtering)
        if ":" in target:
            target_host, target_port_str = target.rsplit(":", 1)
            target_port = int(target_port_str)
        else:
            target_host = target
            target_port = 443  # Default HTTPS port

        await self._serve_tunnel(
            client_reader, HttpAnswer(client_writer), project, target_host, target_port,
            session_id=session_id, location=location, pinned_proxy_id=pinned_proxy_id, tag=tag,
            # Only the client reads these: the target sees what follows the 200.
            established=lambda decision: (
                b"HTTP/1.1 200 Connection Established\r\n" + self._exit_headers(project, decision) + b"\r\n"
            ),
        )

    async def _serve_tunnel(
        self,
        client_reader: asyncio.StreamReader,
        answer: ClientAnswer,
        project: Project,
        target_host: str,
        target_port: int,
        *,
        session_id: str | None,
        location: LocationTarget | None,
        pinned_proxy_id: str | None,
        tag: str | None,
        established: Callable[[ExitDecision], bytes],
        sniff_name: bool = False,
    ) -> None:
        """Either front end's CONNECT to ``target_host:target_port``: select the upstream, verify the exit, note the tag, relay.

        ``established`` words the go-ahead the client gets for the exit decided on; ``sniff_name`` is :meth:`_relay`'s.
        """
        # The request's latency runs from here: selecting and verifying its exit are part of the client's wait.
        timer = RequestTimer()
        # Select upstream proxy scoped to the authenticated project
        proxy = await self._get_upstream_proxy(
            project_id=project.id, session_id=session_id, target_host=target_host, location=location,
            pinned_proxy_id=pinned_proxy_id,
        )
        if not proxy:
            await self._reject_no_proxy(answer, project.id, target_host, session_id, location, pinned_proxy_id)
            return

        decision = await self._verify_exit(
            project, proxy, session_id, location, target_host, answer,
            timer=timer, pinned_proxy_id=pinned_proxy_id,
        )
        if decision is None:
            return
        if self._tag_notes is not None:
            self._tag_notes.note(project, tag, decision)

        use_mitm = project.tls_mitm_mode != MitmMode.OFF and self._mitm_handler is not None
        await self._relay(
            client_reader, answer, decision.proxy, project, target_host, target_port,
            timer=timer,
            established=established(decision),
            use_mitm=use_mitm,
            sniff_name=sniff_name and use_mitm,
            location=location,
        )

    async def _relay(
        self,
        client_reader: asyncio.StreamReader,
        answer: ClientAnswer,
        proxy: Proxy,
        project: Project,
        target_host: str,
        target_port: int,
        *,
        timer: RequestTimer,
        established: bytes | None,
        use_mitm: bool,
        client_head: bytes = b"",
        peer_id: str | None = None,
        location: LocationTarget | None = None,
        sniff_name: bool = False,
    ) -> None:
        """Open the upstream leg to ``target_host:target_port``, relay until either side is done, then close that leg.

        The tail of a CONNECT and the whole of a transparent tunnel connection, once the proxy is selected and verified.

        Args:
            answer: how the client is told when the upstream leg fails; its writer is the client's connection.
            timer: the request's, running since Octoprox took it up; stopped once the upstream leg is up or failed.
            established: written to the client once the upstream leg is up (the CONNECT 200 line); None writes nothing.
            use_mitm: the MITM handler relays both legs once the upstream leg is up.
            client_head: the start of the client's TLS stream the caller already read off the socket, for the handshake.
            peer_id: the tunnel device the connection came from, whose counts take the transfer too.
            location: the place the client asked for, which its completion names.
            sniff_name: the target is an address: the MITM is handed the name the client's ClientHello asks for, read
                once ``established`` is written, and the address only when it names none.
        """
        client_writer = answer.writer
        target = f"{target_host}:{target_port}"
        success = False
        client_disconnected = False
        # Counts the tunnel's bytes as they flow; the completion event below
        # carries only what the meter has not reported yet.
        meter = self._meters.meter(proxy, project.id, peer_id=peer_id, target_host=target_host)
        upstream_writer: asyncio.StreamWriter | None = None
        failure: RequestFailure | None = None

        try:
            # Connect through upstream proxy (handles all protocols)
            upstream_reader, upstream_writer = await self._connect_via_proxy(
                proxy, target_host, target_port, timer
            )
            keep_alive(upstream_writer)

            # Latency: from taking the request up to connection establishment (before tunneling)
            timer.stop()

            if use_mitm and not sniff_name:
                # The handshake must find the client's ClientHello still in the
                # socket. start_tls takes the transport over only a loop turn
                # after it is called, and uvloop hands bytes that arrive
                # meanwhile (the client answering the 200 while the host's
                # certificate is made) to the stream reader, where the
                # handshake never sees them. start_tls resumes reading.
                cast("asyncio.Transport", client_writer.transport).pause_reading()
            if established is not None:
                client_writer.write(established)
                await client_writer.drain()
            success = True

            if use_mitm:
                mitm_host = target_host
                if sniff_name:
                    mitm_host, client_head = await self._sniff_name(client_reader, client_writer, target_host)
                await self._mitm_handler.handle(  # type: ignore[union-attr]
                    client_reader, client_writer, mitm_host, target_port,
                    proxy, project,
                    upstream_reader=upstream_reader,
                    upstream_writer=upstream_writer,
                    meter=meter,
                    client_head=client_head,
                )
            else:
                await self._tunnel(
                    client_reader,
                    client_writer,
                    upstream_reader,
                    upstream_writer,
                    meter=meter,
                )

        # Once the upstream leg is up (success) the client has been told so,
        # or is talking to the origin: an error answer would land inside its
        # tunnel, and the latency already measured is the one to report.
        except TimeoutError as e:
            if not success:
                failure = self._upstream_failure(e, project.id, proxy, timer, 504)
                await self._send_upstream_error(
                    answer, failure, "Gateway Timeout", "Connection to upstream proxy timed out"
                )
        except ConnectionRefusedError as e:
            if not success:
                failure = self._upstream_failure(e, project.id, proxy, timer, 502)
                await self._send_upstream_error(
                    answer, failure, "Bad Gateway", "Upstream proxy refused connection"
                )
        except ConnectionError as e:
            if client_writer.transport.is_closing():
                client_disconnected = True
                logger.debug("Client disconnected", target=target)
            else:
                # A reset on the network: answered below and counted on the Failures page.
                logger.debug("CONNECT error", error=str(e), target=target)
                if not success:
                    failure = self._upstream_failure(e, project.id, proxy, timer, 502)
                    await self._send_upstream_error(answer, failure, "Bad Gateway")
        except Exception as e:
            if client_writer.transport.is_closing():
                client_disconnected = True
                logger.debug("Client disconnected", target=target)
            else:
                # The vendor refusing the handshake or being out of reach is
                # its answer, counted on the Failures page; anything else is a
                # fault here and keeps its traceback.
                if isinstance(e, ProxyError | ProxyConnectionError | OSError):
                    logger.debug("CONNECT error", error=str(e), target=target)
                else:
                    logger.error("CONNECT error", error=str(e), target=target, exc_info=True)
                if not success:
                    failure = self._upstream_failure(e, project.id, proxy, timer, 502)
                    await self._send_upstream_error(answer, failure, "Bad Gateway")
        finally:
            try:
                await self._finish_request(
                    meter, proxy, project.id, timer,
                    success=success, failure=failure, client_gone=client_disconnected,
                    peer_id=peer_id, target_host=target_host, location=location,
                )
            finally:
                if upstream_writer:
                    await close_quietly(upstream_writer)

    async def _sniff_name(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter, address: str
    ) -> tuple[str, bytes]:
        """The name the client's ClientHello asks for, else ``address``, and the bytes read for it, for the handshake.

        A SOCKS5 client that resolved the name itself (``socks5://``) sends only the address, which the MITM can
        neither mint a certificate for nor verify the origin against. The bytes are taken out of the reader, which
        the handshake never sees, as on the transparent front end.
        """
        sniffed = await sniff(client_reader, self._timeout)
        cast("asyncio.Transport", client_writer.transport).pause_reading()
        return sniffed.server_name or address, take_buffered(client_reader)

    async def _finish_request(
        self,
        meter: TrafficMeter,
        proxy: Proxy,
        project_id: str,
        timer: RequestTimer,
        *,
        success: bool,
        failure: RequestFailure | None,
        client_gone: bool = False,
        peer_id: str | None = None,
        target_host: str | None = None,
        location: LocationTarget | None = None,
        demand: bool = True,
    ) -> None:
        """Finish a forwarded request's meter, then publish its completion and, unless it succeeded, its failure.

        A request whose client is gone publishes neither: its meter hands the remainder over itself. Without ``demand``
        (a UDP association) the completion is no demand on the pool and no outcome its strategies score.
        """
        if client_gone:
            # No completion will carry the remainder; hand it over now so
            # the bytes are not lost with the meter.
            meter.report()
        # Finished before anything below can fail: finishing ends the
        # transfer's in-flight count, whatever else happens.
        bytes_sent, bytes_received = meter.finish()
        if client_gone:
            return
        await request_completed.send_async(
            self,
            proxy_id=proxy.id,
            project_id=project_id,
            success=success,
            # Stopped already, unless the request was interrupted: then it stops here, with its step.
            latency_ms=timer.stop(),
            steps=timer.steps,
            bytes_sent=bytes_sent,
            bytes_received=bytes_received,
            peer_id=peer_id,
            target_host=target_host,
            location=location,
            demand=demand,
        )
        # Exactly the requests counted as failures above are logged.
        if not success:
            await self._publish_failure(failure or self._interrupted_failure(project_id, proxy, timer))

    async def _tunnel(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
        meter: TrafficMeter | None = None,
    ) -> tuple[int, int]:
        """Bidirectional tunnel between client and upstream.

        Each direction runs independently until:
        - The reader returns EOF (remote closed their write side)
        - A write fails (remote closed their read side or connection lost)
        - An OS-level error occurs
        - The meter says stop (the connector's traffic limit, interrupt action)

        We wait for both directions to complete naturally, which correctly
        handles half-closed connections (e.g., client sends request, closes
        write side, but still reads the response). A direction stopped by
        the meter, or one whose leg failed, takes the other one down with
        it: the tunnel is being cut, not half-closed, and a failed leg can
        neither send nor receive, so the other direction would wait on its
        peer for nothing.

        Returns:
            Tuple of (bytes_sent, bytes_received) where bytes_sent is data
            sent to upstream (from client) and bytes_received is data
            received from upstream (to client). With a meter these are the
            same numbers the meter holds.
        """
        async def forward(
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
            count: _ByteCounter,
        ) -> tuple[int, bool]:
            """Forward data; return (bytes transferred, whether the tunnel ends: the meter stopped it or a leg failed)."""
            total_bytes = 0
            try:
                while True:
                    data = await reader.read(BUFFER_SIZE)
                    if not data:
                        # Pass the half-close on: a peer that waits for our
                        # EOF before answering (or before closing itself)
                        # would otherwise wait forever. TLS transports
                        # cannot half-close and are left alone, and so is a
                        # leg already closing, which uvloop answers with
                        # RuntimeError once it is closed.
                        if writer.can_write_eof() and not writer.is_closing():
                            writer.write_eof()
                        return total_bytes, False
                    if writer.is_closing():
                        # The other leg closed while this read waited. uvloop
                        # answers a write to it with RuntimeError, not OSError.
                        return total_bytes, True
                    total_bytes += len(data)
                    writer.write(data)
                    try:
                        await writer.drain()
                    finally:
                        # Counted once handed on, whether the drain finished,
                        # failed or was cut; and asked after it, so a block
                        # that landed meanwhile stops the direction here.
                        allowed = count is None or count(len(data))
                    if not allowed:
                        return total_bytes, True
            except (ConnectionResetError, BrokenPipeError, OSError):
                # The leg failed: reset, or given up by keepalive or the user
                # timeout.
                return total_bytes, True

        count_sent: _ByteCounter = meter.add_sent if meter is not None else None
        count_received: _ByteCounter = meter.add_received if meter is not None else None
        task1 = asyncio.create_task(forward(client_reader, upstream_writer, count_sent))
        task2 = asyncio.create_task(forward(upstream_reader, client_writer, count_received))
        tasks: set[asyncio.Task[tuple[int, bool]]] = {task1, task2}

        try:
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if any(t.result()[1] for t in done) and pending:
                    # Cut: the other direction must not wait for a natural end.
                    for t in pending:
                        t.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    pending = set()
        except asyncio.CancelledError:
            # If we're cancelled from outside, cancel both tasks
            task1.cancel()
            task2.cancel()
            # Wait for cleanup, suppressing exceptions
            await asyncio.gather(task1, task2, return_exceptions=True)
            raise

        bytes_sent = task1.result()[0] if not task1.cancelled() else 0
        bytes_received = task2.result()[0] if not task2.cancelled() else 0
        if meter is not None:
            # A cancelled direction never returned its count; the meter did.
            bytes_sent, bytes_received = meter.sent, meter.received
        return bytes_sent, bytes_received


    def _parse_http_url(self, url: str) -> tuple[str, int, str]:
        """Parse an HTTP URL into host, port, and path.

        Args:
            url: Full URL like http://example.com:8080/path or http://example.com/path

        Returns:
            Tuple of (host, port, path)
        """
        # Remove scheme
        if url.startswith("http://"):
            url = url[7:]
        elif url.startswith("https://"):
            url = url[8:]

        # Split path from host
        slash_idx = url.find("/")
        if slash_idx == -1:
            host_port = url
            path = "/"
        else:
            host_port = url[:slash_idx]
            path = url[slash_idx:]

        # Split port from host
        if ":" in host_port:
            host, port_str = host_port.rsplit(":", 1)
            port = int(port_str)
        else:
            host = host_port
            port = 80

        return host, port, path

    async def _handle_http(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        method: str,
        target: str,
        version: str,
        headers: dict[str, str],
        project: Project,
        session_id: str | None = None,
        location: LocationTarget | None = None,
        pinned_proxy_id: str | None = None,
        *,
        tag: str | None = None,
    ) -> None:
        """Handle regular HTTP request forwarding."""
        project_id = project.id
        answer = HttpAnswer(client_writer)
        # Parse target host before proxy selection (needed for domain filtering)
        parsed_host, _, _ = self._parse_http_url(target)

        # The request's latency runs from here, as on the CONNECT path.
        timer = RequestTimer()
        # Select upstream proxy scoped to the authenticated project
        proxy = await self._get_upstream_proxy(
            project_id=project_id, session_id=session_id, target_host=parsed_host, location=location,
            pinned_proxy_id=pinned_proxy_id,
        )
        if not proxy:
            await self._reject_no_proxy(answer, project_id, parsed_host, session_id, location, pinned_proxy_id)
            return

        decision = await self._verify_exit(
            project, proxy, session_id, location, parsed_host, answer,
            timer=timer, pinned_proxy_id=pinned_proxy_id,
        )
        if decision is None:
            return
        if self._tag_notes is not None:
            self._tag_notes.note(project, tag, decision)
        proxy = decision.proxy

        success = False
        meter = self._meters.meter(proxy, project_id, target_host=parsed_host)
        upstream_writer: asyncio.StreamWriter | None = None
        failure: RequestFailure | None = None

        # Check if this is a SOCKS proxy
        is_socks = proxy.protocol in (ProxyProtocol.SOCKS4, ProxyProtocol.SOCKS5)

        try:
            if is_socks:
                # For SOCKS: tunnel to target, then send normal HTTP request
                target_host, target_port, path = self._parse_http_url(target)
                upstream_reader, upstream_writer = await self._connect_via_proxy(
                    proxy, target_host, target_port, timer
                )
                # Send request with relative path (direct to target)
                request_line = f"{method} {path} {version}\r\n"
            else:
                # For HTTP proxy: connect directly to proxy, send full URL
                timer.enter(Step.CONNECT)
                upstream_reader, upstream_writer = await asyncio.wait_for(
                    asyncio.open_connection(proxy.host, proxy.port),
                    timeout=self._timeout,
                )
                # Send request with full URL (proxy style)
                request_line = f"{method} {target} {version}\r\n"
            timer.enter(Step.RESPONSE)

            # At this point upstream_writer is always assigned
            assert upstream_writer is not None
            keep_alive(upstream_writer)

            request_line_bytes = request_line.encode()
            upstream_writer.write(request_line_bytes)
            meter.add_sent(len(request_line_bytes))

            # Forward headers, adding proxy auth for HTTP proxies only
            # (SOCKS auth is handled during tunnel establishment)
            if not is_socks and proxy.username and proxy.password:
                credentials = base64.b64encode(
                    f"{proxy.username}:{proxy.password}".encode()
                ).decode()
                auth_header = f"Proxy-Authorization: Basic {credentials}\r\n".encode()
                upstream_writer.write(auth_header)
                meter.add_sent(len(auth_header))

            relayed = self._end_to_end_headers(headers, HOP_BY_HOP_REQUEST_HEADERS)
            # We serve one exchange per connection, so say so: an upstream
            # that honours it will close after the body instead of waiting
            # for a second request that never comes.
            relayed["connection"] = "close"
            for key, value in relayed.items():
                header_line = f"{key}: {value}\r\n".encode()
                upstream_writer.write(header_line)
                meter.add_sent(len(header_line))
            upstream_writer.write(b"\r\n")
            meter.add_sent(2)

            # Forward request body if present, in chunks so a large upload is
            # metered as it goes rather than buffered whole.
            content_length = int(headers.get("content-length", 0))
            remaining = content_length
            while remaining > 0:
                try:
                    chunk = await asyncio.wait_for(
                        client_reader.read(min(BUFFER_SIZE, remaining)),
                        timeout=self._timeout,
                    )
                except TimeoutError as e:
                    raise _ClientStalledError(
                        f"The client sent no more of the request body for {self._timeout:g} seconds"
                    ) from e
                if not chunk:
                    raise _ClientClosedError("Client closed the connection mid-body")
                remaining -= len(chunk)
                upstream_writer.write(chunk)
                await upstream_writer.drain()
                if not meter.add_sent(len(chunk)):
                    # Cut by the connector's traffic limit before any response
                    # was started, so the client can still be told why.
                    status = meter.limit_status
                    message = "The connector serving this request has reached its traffic limit."
                    failure = build_failure(
                        project_id, FailureKind.TRAFFIC_LIMIT_EXCEEDED, status, message, proxy=proxy, timer=timer
                    )
                    await answer.refuse(
                        failure, TRAFFIC_LIMIT_REASONS.get(status, "Bandwidth Limit Exceeded"),
                        message=message, extra_headers=[TRAFFIC_LIMIT_PROXY_STATUS],
                    )
                    return

            await upstream_writer.drain()

            # Read response status line - this marks successful proxy connection
            response_line = await asyncio.wait_for(
                upstream_reader.readline(),
                timeout=self._timeout,
            )
            meter.add_received(len(response_line))

            # Latency: from taking the request up to the first response line (connection establishment)
            timer.stop()
            success = True

            client_writer.write(response_line)

            # Read response headers, then relay the end-to-end ones with the
            # vendor's original spelling. Hop-by-hop names (Connection,
            # Keep-Alive, Proxy-Authenticate...) describe the upstream leg
            # and are replaced by our own Connection: close.
            response_headers: dict[str, str] = {}
            raw_lines: list[tuple[str | None, bytes]] = []
            while True:
                line = await upstream_reader.readline()
                meter.add_received(len(line))
                if line in (b"\r\n", b"\n", b""):
                    break
                line_str = line.decode("utf-8", errors="replace").strip()
                if ":" in line_str:
                    key, value = line_str.split(":", 1)
                    name = key.strip().lower()
                    response_headers[name] = value.strip()
                    raw_lines.append((name, line))
                else:
                    raw_lines.append((None, line))

            relayed_names = set(
                self._end_to_end_headers(response_headers, HOP_BY_HOP_RESPONSE_HEADERS)
            )
            exit_headers = self._exit_headers(project, decision)
            for relayed_name, line in raw_lines:
                if exit_headers and relayed_name is not None and relayed_name.startswith(EXIT_HEADER_PREFIX):
                    continue
                if relayed_name is None or relayed_name in relayed_names:
                    client_writer.write(line)
            client_writer.write(exit_headers)
            client_writer.write(b"Connection: close\r\n\r\n")

            await client_writer.drain()

            # Forward response body (not included in latency measurement)
            resp_content_length = response_headers.get("content-length")
            transfer_encoding = response_headers.get("transfer-encoding", "")

            if transfer_encoding.lower() == "chunked":
                await self._forward_chunked(upstream_reader, client_writer, meter)
            elif resp_content_length:
                remaining = int(resp_content_length)
                while remaining > 0:
                    chunk = await upstream_reader.read(min(BUFFER_SIZE, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    client_writer.write(chunk)
                    await client_writer.drain()
                    if not meter.add_received(len(chunk)):
                        # Interrupted by the connector's traffic limit: the
                        # client sees a truncated body and a closed connection.
                        break

        # Once the vendor's status line is relayed (success) an error answer
        # would land inside its response, and the latency already measured
        # is the one to report: the client sees the response cut short.
        except TimeoutError as e:
            if not success:
                failure = self._upstream_failure(e, project_id, proxy, timer, 504)
                await self._send_upstream_error(
                    answer, failure, "Gateway Timeout", "Connection to upstream proxy timed out"
                )
        except ConnectionRefusedError as e:
            if not success:
                failure = self._upstream_failure(e, project_id, proxy, timer, 502)
                await self._send_upstream_error(
                    answer, failure, "Bad Gateway", "Upstream proxy refused connection"
                )
        except Exception as e:
            logger.error("HTTP forward error", error=str(e), target=target)
            if not success:
                failure = self._upstream_failure(e, project_id, proxy, timer, 502)
                await self._send_upstream_error(answer, failure, "Bad Gateway")
        finally:
            # Finished first, as on the CONNECT path: it ends the in-flight count.
            bytes_sent, bytes_received = meter.finish()
            if upstream_writer:
                await close_quietly(upstream_writer)
            await request_completed.send_async(
                self,
                proxy_id=proxy.id,
                project_id=project_id,
                success=success,
                # Stopped already (a traffic limit's failure stopped it too), unless the request was interrupted.
                latency_ms=timer.stop(),
                steps=timer.steps,
                bytes_sent=bytes_sent,
                bytes_received=bytes_received,
                target_host=parsed_host,
                location=location,
            )
            if not success:
                await self._publish_failure(failure or self._interrupted_failure(project_id, proxy, timer))

    async def _forward_chunked(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        meter: TrafficMeter | None = None,
    ) -> int:
        """Forward chunked transfer encoding and return total bytes read.

        Stops early, leaving the body incomplete, when the meter says the
        connector's traffic limit cut the transfer.
        """
        total_bytes = 0

        def count(n: int) -> bool:
            nonlocal total_bytes
            total_bytes += n
            return meter.add_received(n) if meter is not None else True

        while True:
            # Read chunk size line
            size_line = await reader.readline()
            writer.write(size_line)
            if not count(len(size_line)):
                break

            size_str = size_line.decode("utf-8", errors="replace").strip()
            chunk_size = int(size_str.split(";")[0], 16)

            if chunk_size == 0:
                # Final chunk - read trailing CRLF
                trailing = await reader.readline()
                writer.write(trailing)
                count(len(trailing))
                break

            # Read chunk data + CRLF in pieces, so a large chunk is metered
            # as it flows rather than buffered whole.
            remaining = chunk_size + 2
            stopped = False
            while remaining > 0:
                piece = await reader.readexactly(min(BUFFER_SIZE, remaining))
                remaining -= len(piece)
                writer.write(piece)
                await writer.drain()
                if not count(len(piece)):
                    stopped = True
                    break
            if stopped:
                break

        await writer.drain()
        return total_bytes


class _AssociationRequest:
    """What a running association asks of the request it is: its meter at each flush, its QUIC connections counted on
    their host rows and checked against the connector's domain blacklist, whether its connector still takes UDP in the
    snapshot in force, and its session's binding kept fresh on each sweep."""

    __slots__ = (
        "_connector_id", "_domains", "_location", "_meter", "_meters", "_project_id", "_proxy_id", "_router",
        "_session_id", "_snapshot", "_verdicts",
    )

    def __init__(
        self, router: Router, meters: RequestMetering, meter: TrafficMeter, auth: AuthResult, proxy: Proxy
    ) -> None:
        self._router = router
        self._meters = meters
        self._meter = meter
        self._project_id = auth.project.id
        # The session whose binding each sweep keeps fresh: none for a pinned association, which, as a pinned request,
        # neither reads nor moves it.
        self._session_id = auth.sessid if auth.proxy_id is None else None
        self._location = auth.location
        self._proxy_id = proxy.id
        self._connector_id = proxy.connector_id
        # The snapshot the domain filter was last read from, the filter it had, and the verdicts by site name under it.
        self._snapshot: RoutingSnapshot | None = None
        self._domains: RoutingConfig | None = None
        self._verdicts: dict[str, bool] = {}

    def flush(self, counts: SiteCounts) -> bool:
        """Each site's bytes on its host row, a connection without a name on ``HOST_HTTP3``, all through the one meter;
        False once the connector's traffic limit cuts it."""
        meter = self._meter
        for name, (sent, received) in counts.items():
            meter.add_for(name or HOST_HTTP3, sent, received)
        return meter.allowed

    def count_connection(self, name: str | None, answered: bool, latency_ms: float) -> None:
        self._meters.record_host_request(
            self._proxy_id, self._project_id, name or HOST_HTTP3, answered, latency_ms, location=self._location
        )

    def filters_names(self) -> bool:
        return self._domain_filter() is not None

    def allows(self, name: str) -> bool:
        domains = self._domain_filter()
        if domains is None:
            return True
        allowed = self._verdicts.get(name)
        if allowed is None:
            if len(self._verdicts) >= _MAX_VERDICTS:
                # A client sending to ever new sites cannot grow them for the association's life.
                self._verdicts.clear()
            allowed = self._verdicts[name] = is_domain_allowed(name, domains)
        return allowed

    def takes_udp(self) -> bool:
        return self._router.takes_udp(self._connector_id)

    def hold(self) -> None:
        if self._session_id is not None:
            self._router.hold_session(self._project_id, self._session_id, self._proxy_id)

    def _domain_filter(self) -> RoutingConfig | None:
        """The connector's domain blacklist in the snapshot in force, read again only once the snapshot changed; the
        verdicts start over when the filter did."""
        snapshot = self._router.snapshot
        if snapshot is not self._snapshot:
            self._snapshot = snapshot
            domains = self._router.udp_domain_filter(self._connector_id)
            if domains is not self._domains:
                self._domains, self._verdicts = domains, {}
        return self._domains


def keep_alive(writer: asyncio.StreamWriter) -> None:
    """Have the kernel give a relayed leg up once its peer vanished, idle or with data on its way, so the relay ends.

    Best effort: a socket that takes no TCP options (a test's stand-in, a
    Unix socket) is left as it is.
    """
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        set_keepalive(
            sock,
            idle=KEEPALIVE_IDLE_SECONDS,
            interval=KEEPALIVE_INTERVAL_SECONDS,
            probes=KEEPALIVE_PROBES,
            user_timeout_ms=USER_TIMEOUT_MS,
        )
    except OSError as exc:
        logger.debug("TCP keepalive not set", error=error_text(exc))


def is_connect_udp(method: str, headers: dict[str, str]) -> bool:
    """Whether a request is RFC 9298's CONNECT-UDP over HTTP/1.1: a GET whose Upgrade lists ``connect-udp`` (any case,
    anywhere in the list). One always does, so a GET for a ``/.well-known/masque/udp/`` path without it is an ordinary
    request."""
    if method.upper() != "GET":
        return False
    for protocol in headers.get("upgrade", "").split(","):
        # A protocol may carry a version after a slash (RFC 9110 section 7.8); connect-udp has none.
        if protocol.strip().partition("/")[0].lower() == CONNECT_UDP_TOKEN:
            return True
    return False


def _upstream_answer(error: BaseException) -> tuple[int, str, str | None]:
    """The status, reason and message for a request whose upstream failed to connect, as the relay words them."""
    if isinstance(error, TimeoutError):
        return 504, "Gateway Timeout", "Connection to upstream proxy timed out"
    if isinstance(error, ConnectionRefusedError):
        return 502, "Bad Gateway", "Upstream proxy refused connection"
    return 502, "Bad Gateway", None


async def close_quietly(writer: asyncio.StreamWriter) -> None:
    """Close a leg that is done with, never raising; one still open after ``CLOSE_TIMEOUT_SECONDS`` is aborted."""
    writer.close()
    try:
        async with asyncio.timeout(CLOSE_TIMEOUT_SECONDS):
            await writer.wait_closed()
    except TimeoutError:
        writer.transport.abort()
    except Exception:
        pass

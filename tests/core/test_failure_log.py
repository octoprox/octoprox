# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for the failure log: describing a failure, counting it, folding a burst, capping a window, writing to Redis.

The window's shape is read off what the log hands the client's
``failures_batch``, on a stand-in client; what Redis ends up holding, and
what becomes of a window Redis does not answer for, against the real Redis
test container.
"""

import asyncio
import json
import socket
import ssl
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from python_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError

from api.core import utc_now
from api.core.failure_log import (
    MAX_MESSAGE_CHARS,
    FailureLog,
    RequestFailure,
    RequestInfo,
    build_failure,
    classify_upstream_error,
    set_request_info,
    socks_reply,
)
from api.core.http_tunnel import TunnelRefusedError, UpstreamRefusalError
from api.core.job_stats import job_stats
from api.core.stats import FailureKind
from api.core.timing import RequestTimer, Step
from api.core.workers import WorkerName
from api.db.redis import (
    FAILURE_LOG_KEY,
    FAILURE_WINDOWS,
    BatchChannel,
    BatchId,
    BatchOutcome,
    BatchPart,
    BatchReply,
    RedisClient,
)
from api.models.proxy import Proxy, ProxyProtocol
from tests.waits import running, until


def _settings(**overrides: Any) -> Any:
    values = {
        "failure_log_enabled": True,
        "failure_log_max_entries": 1000,
        "failure_log_retention_hours": 168,
        "failure_log_max_per_window": 100,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _proxy(protocol: ProxyProtocol = ProxyProtocol.HTTP) -> Proxy:
    return Proxy(
        host="gate.vendor.example",
        port=7000,
        protocol=protocol,
        username="vendor-user",
        password="s3cret-pass",
        connector_id="connector-1",
    )


def _recording_redis() -> MagicMock:
    """A client that takes every window whole: ``failures_batch`` records what it is handed, every part lands."""

    def prepare(entries: list[Any], counts: dict[Any, int], **_: Any) -> list[BatchPart]:
        items = len(entries) + len(counts)
        return [BatchPart(BatchId(BatchChannel.FAILURES, 1), (), (), items)] if items else []

    redis = MagicMock(spec=RedisClient)
    redis.failures_batch.side_effect = prepare
    redis.send_batch = AsyncMock(side_effect=lambda parts: [BatchReply(BatchOutcome.APPLIED, 1) for _ in parts])
    return redis


def _ms(at: datetime) -> int:
    return int(at.replace(tzinfo=UTC).timestamp() * 1000)


def _fields(example: Any) -> dict[str, Any]:
    """What a window's example says about the failure."""
    return dict(json.loads(example.fields))


def _failure(**overrides: Any) -> RequestFailure:
    values: dict[str, Any] = {
        "project_id": "project-1",
        "kind": FailureKind.UPSTREAM_TIMEOUT,
        "status": 504,
        "message": "No answer from the upstream proxy within 30 seconds",
        "target": "example.com:443",
        "method": "CONNECT",
        "proxy_id": "proxy-1",
        "connector_id": "connector-1",
        "proxy": "gate.vendor.example:7000",
        "latency_ms": 30000.0,
    }
    values.update(overrides)
    return RequestFailure(**values)


class TestBuildFailure:
    async def test_fills_in_what_the_connection_asked_for(self) -> None:
        # Run in a task of its own so the request info does not leak into other tests.
        async def run() -> RequestFailure:
            set_request_info(RequestInfo(
                target="example.com:443", method="CONNECT", session_id="s1", location="US/NY",
                peer_id="peer-1", peer_name="laptop",
            ))
            return build_failure(
                "project-1", FailureKind.UPSTREAM_REJECTED, 502, "407 Proxy Authentication Required",
                proxy=_proxy(), exc=ProxyError("407 Proxy Authentication Required", error_code=407),
                latency_ms=12.345, upstream_status=407,
            )

        failure = await asyncio.create_task(run())
        assert failure.target == "example.com:443"
        assert failure.method == "CONNECT"
        assert failure.session_id == "s1"
        assert failure.location == "US/NY"
        assert (failure.peer_id, failure.peer_name) == ("peer-1", "laptop")
        assert failure.proxy == "gate.vendor.example:7000"
        assert failure.connector_id == "connector-1"
        assert failure.error_type == "ProxyError"
        assert failure.upstream_status == 407
        assert failure.latency_ms == 12.3

    async def test_explicit_method_and_target_win(self) -> None:
        async def run() -> RequestFailure:
            set_request_info(RequestInfo(target="example.com:443", method="CONNECT"))
            return build_failure(
                "project-1", FailureKind.INTERCEPTED_REQUEST_FAILED, 502, "boom",
                method="POST", target="https://example.com/api",
            )

        failure = await asyncio.create_task(run())
        assert (failure.method, failure.target) == ("POST", "https://example.com/api")

    def test_without_request_info_the_fields_stay_empty(self) -> None:
        failure = build_failure("project-1", FailureKind.NO_PROXY_AVAILABLE, 502, "none")
        assert failure.target is None and failure.session_id is None and failure.proxy is None

    def test_upstream_credentials_never_reach_the_log(self) -> None:
        proxy = _proxy()
        failure = build_failure(
            "project-1", FailureKind.UPSTREAM_ERROR, 502,
            f"curl: (56) could not reach {proxy.url}, password was {proxy.password}",
            proxy=proxy,
        )
        assert "s3cret-pass" not in failure.message
        assert "vendor-user:" not in failure.message
        assert "http://gate.vendor.example:7000" in failure.message

    def test_the_vendors_message_is_scrubbed_like_the_message(self) -> None:
        proxy = _proxy()
        failure = build_failure(
            "project-1", FailureKind.UPSTREAM_REJECTED, 502, "403 Forbidden", proxy=proxy, upstream_status=403,
            upstream_message=f"x-error: bad password {proxy.password} for https://vendor.example/zone?key=SECRET",
        )
        assert failure.upstream_message == "x-error: bad password **** for https://vendor.example/zone"

    def test_percent_encoded_passwords_are_scrubbed_too(self) -> None:
        proxy = _proxy().model_copy(update={"username": "u", "password": "p@ss/word"})
        failure = build_failure("project-1", FailureKind.UPSTREAM_ERROR, 502, "proxy http://u:p%40ss%2Fword@gate", proxy=proxy)
        assert "p%40ss%2Fword" not in failure.message

    def test_queries_of_quoted_urls_are_cut(self) -> None:
        # rnet's error text names the full request URL.
        message = 'is_connect error: wreq::Error { kind: Request, url: "https://example.com/search?token=SECRET" }'
        failure = build_failure("project-1", FailureKind.INTERCEPTED_REQUEST_FAILED, 502, message)
        assert "SECRET" not in failure.message
        assert 'url: "https://example.com/search"' in failure.message

    def test_credentials_of_quoted_urls_are_cut(self) -> None:
        message = "login refused at https://admin:hunter2@api.vendor.example/v1"
        failure = build_failure("project-1", FailureKind.UPSTREAM_ERROR, 502, message)
        assert failure.message == "login refused at https://api.vendor.example/v1"

    def test_long_messages_are_cut(self) -> None:
        failure = build_failure("project-1", FailureKind.UPSTREAM_ERROR, 502, "x" * 5000)
        assert len(failure.message) == MAX_MESSAGE_CHARS


    def test_a_timer_gives_the_latency_the_step_it_failed_in_and_each_step_s_time(self) -> None:
        timer = RequestTimer()
        timer.enter(Step.CONNECT)
        timer.enter(Step.HANDSHAKE)

        failure = build_failure("p1", FailureKind.UPSTREAM_TIMEOUT, 504, "timed out", proxy=_proxy(), timer=timer)

        assert failure.step == "handshake"
        assert failure.steps is not None and set(failure.steps) == {"route", "connect", "handshake"}
        assert failure.latency_ms == round(timer.stop(), 1)

    def test_without_a_timer_there_are_no_steps(self) -> None:
        """A refusal before any proxy, or a request inside an intercepted connection."""
        failure = build_failure("p1", FailureKind.NO_PROXY_AVAILABLE, 502, "none")
        assert (failure.step, failure.steps) == (None, None)


class TestClassifyUpstreamError:
    def test_http_vendor_refusal_carries_its_status(self) -> None:
        exc = ProxyError("407 Proxy Authentication Required", error_code=407)
        assert classify_upstream_error(exc, _proxy()) == (FailureKind.UPSTREAM_REJECTED, 407)

    def test_socks_reply_code_is_not_an_http_status(self) -> None:
        exc = ProxyError("Host unreachable", error_code=4)
        assert classify_upstream_error(exc, _proxy(ProxyProtocol.SOCKS5)) == (FailureKind.UPSTREAM_REJECTED, None)

    def test_a_dropped_handshake_is_an_error_not_a_refusal(self) -> None:
        exc = ProxyError("Connection closed unexpectedly")
        assert classify_upstream_error(exc, _proxy()) == (FailureKind.UPSTREAM_ERROR, None)

    def test_timeouts(self) -> None:
        assert classify_upstream_error(TimeoutError(), _proxy())[0] is FailureKind.UPSTREAM_TIMEOUT
        assert classify_upstream_error(ProxyTimeoutError("t"), _proxy())[0] is FailureKind.UPSTREAM_TIMEOUT

    def test_unreachable(self) -> None:
        assert classify_upstream_error(ConnectionRefusedError(), _proxy())[0] is FailureKind.UPSTREAM_UNREACHABLE
        refused = ProxyConnectionError(61, "Could not connect to proxy")
        assert classify_upstream_error(refused, _proxy())[0] is FailureKind.UPSTREAM_UNREACHABLE

    def test_socks_credential_refusal_is_a_refusal(self) -> None:
        exc = ProxyError("Username and password authentication failure")
        assert classify_upstream_error(exc, _proxy(ProxyProtocol.SOCKS5)) == (FailureKind.UPSTREAM_REJECTED, None)

    def test_no_route_and_unresolvable_names_are_unreachable(self) -> None:
        assert classify_upstream_error(OSError(65, "No route to host"), _proxy())[0] is FailureKind.UPSTREAM_UNREACHABLE
        assert classify_upstream_error(OSError("Multiple exceptions: ..."), _proxy())[0] is FailureKind.UPSTREAM_UNREACHABLE
        name_error = socket.gaierror(8, "nodename nor servname provided")
        assert classify_upstream_error(name_error, _proxy())[0] is FailureKind.UPSTREAM_UNREACHABLE
        assert classify_upstream_error(ssl.SSLError("bad handshake"), _proxy())[0] is FailureKind.UPSTREAM_ERROR
        assert classify_upstream_error(ConnectionResetError(), _proxy())[0] is FailureKind.UPSTREAM_ERROR

    def test_anything_else(self) -> None:
        assert classify_upstream_error(ValueError("bad"), _proxy()) == (FailureKind.UPSTREAM_ERROR, None)

    def test_a_refusal_of_octoproxs_own_says_what_its_code_is_whatever_the_rows_protocol(self) -> None:
        """An HTTP row's vendor can refuse in SOCKS5 (its UDP port): the code is then a reply code, not a status."""
        http_refusal = TunnelRefusedError(403, "Forbidden", "zone closed")
        socks_refusal = _SocksRefusedError("Connection refused by destination host", 5)
        for proxy in (_proxy(), _proxy(ProxyProtocol.SOCKS5)):
            assert classify_upstream_error(http_refusal, proxy) == (FailureKind.UPSTREAM_REJECTED, 403)
            assert classify_upstream_error(socks_refusal, proxy) == (FailureKind.UPSTREAM_REJECTED, None)
            assert (socks_reply(http_refusal, proxy), socks_reply(socks_refusal, proxy)) == (None, 5)


class _SocksRefusedError(UpstreamRefusalError):
    """A vendor refusing in SOCKS5, as Octoprox's own SOCKS5 client words it."""

    @property
    def socks_reply(self) -> int | None:
        return self.error_code


class TestSocksReply:
    def test_a_socks5_vendors_reply_code(self) -> None:
        exc = ProxyError("Connection refused by destination host", error_code=5)
        assert socks_reply(exc, _proxy(ProxyProtocol.SOCKS5)) == 5

    def test_nothing_else_has_one(self) -> None:
        assert socks_reply(ProxyError("407 Proxy Authentication Required", error_code=407), _proxy()) is None
        assert socks_reply(ProxyError("91", error_code=91), _proxy(ProxyProtocol.SOCKS4)) is None
        assert socks_reply(ProxyError("Username and password authentication failure"), _proxy(ProxyProtocol.SOCKS5)) is None
        assert socks_reply(TimeoutError(), _proxy(ProxyProtocol.SOCKS5)) is None


class TestWindow:
    async def test_a_burst_of_the_same_failure_is_one_example_and_counted_in_full(self) -> None:
        redis = _recording_redis()
        log = FailureLog(redis, _settings())
        start = utc_now()
        for i in range(500):
            log.record(_failure(at=start + timedelta(milliseconds=i), latency_ms=float(1000 + i % 2 * 2000)))

        assert await log.flush() == 2  # one example, one count
        (entries, counts), kwargs = redis.failures_batch.call_args
        assert kwargs == {"max_entries": 1000, "retention_seconds": 168 * 3600}
        (example,) = entries
        assert (example.project_id, example.kind, example.count) == ("project-1", "upstream_timeout", 500)
        assert (example.first_ms, example.last_ms) == (_ms(start), _ms(start + timedelta(milliseconds=499)))
        assert example.latency_total / example.latency_n == 2000.0
        assert _fields(example)["target"] == "example.com:443"
        assert counts == {("project-1", "connector-1", "upstream_timeout", None): 500}

    async def test_the_session_does_not_split_a_burst_but_the_target_does(self) -> None:
        redis = _recording_redis()
        log = FailureLog(redis, _settings())
        log.record(_failure(session_id="a"))
        log.record(_failure(session_id="b"))
        log.record(_failure(target="other.example:443"))

        await log.flush()
        entries = redis.failures_batch.call_args.args[0]
        assert sorted(e.count for e in entries) == [1, 2]

    async def test_the_step_splits_a_burst_and_the_first_one_s_timings_are_written_in(self) -> None:
        """A timeout in preflight and one in the handshake are two failures; one's own timings are not."""
        redis = _recording_redis()
        log = FailureLog(redis, _settings())
        log.record(_failure(step="handshake", steps={"route": 1.0, "handshake": 29999.0}))
        log.record(_failure(step="handshake", steps={"route": 3.0, "handshake": 29997.0}))
        log.record(_failure(step="preflight", steps={"route": 1.0, "preflight": 29999.0}))

        await log.flush()
        entries = sorted(redis.failures_batch.call_args.args[0], key=lambda e: e.count)
        assert [(e.count, _fields(e)["step"]) for e in entries] == [(1, "preflight"), (2, "handshake")]
        assert _fields(entries[1])["steps"] == {"route": 1.0, "handshake": 29999.0}

    async def test_past_the_cap_failures_are_counted_but_not_kept(self) -> None:
        redis = _recording_redis()
        log = FailureLog(redis, _settings(failure_log_max_per_window=2))
        for i in range(5):
            log.record(_failure(target=f"host{i}.example:443"))
        # Another kind, and another project, each have their own allowance.
        log.record(_failure(kind=FailureKind.UPSTREAM_REJECTED, upstream_status=407))
        log.record(_failure(project_id="project-2"))

        await log.flush()
        entries, counts = redis.failures_batch.call_args.args
        kept = [(e.project_id, e.kind) for e in entries]
        assert kept.count(("project-1", "upstream_timeout")) == 2
        assert kept.count(("project-1", "upstream_rejected")) == 1
        assert kept.count(("project-2", "upstream_timeout")) == 1
        assert counts == {
            ("project-1", "connector-1", "upstream_timeout", None): 5,
            ("project-1", "connector-1", "upstream_rejected", 407): 1,
            ("project-2", "connector-1", "upstream_timeout", None): 1,
        }

    async def test_a_flood_of_one_kind_leaves_room_for_another(self) -> None:
        redis = _recording_redis()
        log = FailureLog(redis, _settings(failure_log_max_per_window=10))
        for i in range(1000):
            log.record(_failure(target=f"host{i}.example:443"))
        log.record(_failure(kind=FailureKind.UPSTREAM_REJECTED, upstream_status=407, message="407"))

        await log.flush()
        kinds = [e.kind for e in redis.failures_batch.call_args.args[0]]
        assert kinds.count("upstream_timeout") == 10
        assert kinds.count("upstream_rejected") == 1

    async def test_every_gateway_names_the_same_failure_alike(self) -> None:
        """The fingerprint is the row in Redis: equal failures on any gateway share it, whatever their time and session."""
        start = utc_now()
        one, other = _failure(session_id="a", at=start), _failure(session_id="b", at=start + timedelta(minutes=5))
        assert one.fingerprint() == other.fingerprint()
        assert one.fingerprint() != _failure(target="other.example:443").fingerprint()
        refused = _failure(kind=FailureKind.UPSTREAM_REJECTED, upstream_status=403, upstream_message="zone closed")
        assert refused.fingerprint() != _failure(
            kind=FailureKind.UPSTREAM_REJECTED, upstream_status=403, upstream_message="target blocked"
        ).fingerprint()

    async def test_the_vendors_message_is_written_in(self) -> None:
        redis = _recording_redis()
        log = FailureLog(redis, _settings())
        log.record(_failure(kind=FailureKind.UPSTREAM_REJECTED, upstream_status=403, upstream_message="zone closed"))
        await log.flush()
        (example,) = redis.failures_batch.call_args.args[0]
        assert _fields(example)["upstream_message"] == "zone closed"

    async def test_a_failure_without_a_connector_is_counted_without_one(self) -> None:
        redis = _recording_redis()
        log = FailureLog(redis, _settings())
        log.record(_failure(connector_id=None, proxy_id=None, proxy=None, kind=FailureKind.NO_PROXY_AVAILABLE))
        await log.flush()
        assert redis.failures_batch.call_args.args[1] == {("project-1", None, "no_proxy_available", None): 1}

    async def test_a_publish_starts_a_new_window(self) -> None:
        redis = _recording_redis()
        log = FailureLog(redis, _settings(failure_log_max_per_window=1))
        log.record(_failure())
        await log.flush()
        log.record(_failure(target="next.example:443"))
        assert await log.flush() == 2
        assert _fields(redis.failures_batch.call_args.args[0][0])["target"] == "next.example:443"
        assert await log.flush() == 0

    async def test_connector_names_are_written_in(self) -> None:
        redis = _recording_redis()
        log = FailureLog(redis, _settings(), connector_name=lambda cid: {"connector-1": "Bright Data"}.get(cid))
        log.record(_failure())
        log.record(_failure(connector_id=None, proxy_id=None, proxy=None, kind=FailureKind.NO_PROXY_AVAILABLE))
        await log.flush()
        entries = redis.failures_batch.call_args.args[0]
        names = {e.kind: _fields(e).get("connector_name") for e in entries}
        assert names == {"upstream_timeout": "Bright Data", "no_proxy_available": None}

    async def test_a_removed_project_is_forgotten(self) -> None:
        redis = _recording_redis()
        log = FailureLog(redis, _settings(failure_log_max_per_window=1))
        log.record(_failure())
        log.record(_failure(target="over.example:443"))
        log.record(_failure(project_id="project-2"))
        log.forget("project-1")

        await log.flush()
        entries, counts = redis.failures_batch.call_args.args
        assert [e.project_id for e in entries] == ["project-2"]
        assert {key[0] for key in counts} == {"project-2"}

    async def test_a_removed_connector_loses_its_counts_but_not_its_examples(self) -> None:
        redis = _recording_redis()
        log = FailureLog(redis, _settings())
        log.record(_failure(connector_id="gone"))
        log.record(_failure(connector_id="kept", target="other.example:443"))
        log.forget_connector("gone")

        await log.flush()
        entries, counts = redis.failures_batch.call_args.args
        assert len(entries) == 2
        assert {key[1] for key in counts} == {"kept"}

    async def test_a_publish_with_nothing_counted_sends_nothing(self) -> None:
        redis = _recording_redis()
        log = FailureLog(redis, _settings())
        assert await log.flush() == 0
        assert not redis.send_batch.called

    async def test_examples_left_without_counts_still_go(self) -> None:
        """A connector forgotten after its failures were kept: its examples belong to the project and still go."""
        redis = _recording_redis()
        log = FailureLog(redis, _settings())
        log.record(_failure(connector_id="gone"))
        log.forget_connector("gone")
        await log.flush()
        entries, counts = redis.failures_batch.call_args.args
        assert (len(entries), counts) == (1, {})


    async def test_pending_is_the_window_s_examples_and_counts(self) -> None:
        """What a stop that cannot reach Redis reports as lost."""
        log = FailureLog(None, _settings())
        for _ in range(3):
            log.record(_failure())
        log.record(_failure(kind=FailureKind.UPSTREAM_REJECTED, upstream_status=407))

        # Two examples, two counts.
        assert log.pending == 4


class TestCountKeys:
    def test_round_trip(self) -> None:
        for key in [
            ("p-1", "c-1", "upstream_rejected", 407),
            ("p-1", None, "no_proxy_available", None),
        ]:
            assert FAILURE_WINDOWS.entity(FAILURE_WINDOWS.key(key)) == key

    def test_foreign_keys_are_ignored(self) -> None:
        assert FAILURE_WINDOWS.entity("o6:host:metrics:p:c:example.com") is None
        assert FAILURE_WINDOWS.entity("o6:failure:metrics:p:c:kind") is None
        assert FAILURE_WINDOWS.entity("o6:failure:metrics:p:c:kind:abc") is None
        assert FAILURE_WINDOWS.entity("o6:failure:metrics:p::kind:407") is None
        assert FAILURE_WINDOWS.entity("failure:metrics:p:c:kind:407") is None  # a 5.x key
        assert FAILURE_WINDOWS.entity("p:c:kind:407") is None  # the shape without the prefix


ALL_KINDS = [kind.value for kind in FailureKind]


async def _counted(redis_client: RedisClient) -> dict[Any, int]:
    """The failure counts Redis holds by key, as the metrics flush takes them, left in place."""
    counts: dict[Any, int] = {}
    for key in await redis_client.client.smembers(FAILURE_WINDOWS.index):
        count = int(await redis_client.client.hget(key, "failure_count") or 0)
        if count > 0:
            counts[FAILURE_WINDOWS.entity(key)] = count
    return counts


class Outage:
    """Makes the batch sends fail, as an unreachable Redis does, while it is on; records every send.

    With ``reply_lost`` the send is applied and only its reply lost, and ``refusals`` is how many of the next sends Redis
    refuses every part of, running none, as it does while another script overruns (``BUSY``).
    """

    def __init__(self, redis_client: RedisClient, monkeypatch: pytest.MonkeyPatch) -> None:
        self.on = False
        self.reply_lost = False
        self.refusals = 0
        self.sends: list[list[BatchPart]] = []
        real = redis_client.send_batch

        async def send(parts: list[BatchPart]) -> list[BatchReply]:
            self.sends.append(list(parts))
            if self.refusals:
                self.refusals -= 1
                return [BatchReply(BatchOutcome.REFUSED) for _ in parts]
            if self.on and not self.reply_lost:
                raise ConnectionError("Error 111 connecting to redis:6379. Connection refused.")
            replies = await real(parts)
            if self.on:
                raise ConnectionError("Connection closed by server.")
            return replies

        monkeypatch.setattr(redis_client, "send_batch", send)


@pytest.fixture
def outage(redis_client: RedisClient, monkeypatch: pytest.MonkeyPatch) -> Outage:
    return Outage(redis_client, monkeypatch)


class TestInRedis:
    async def test_examples_read_back_the_one_added_to_last_first(self, redis_client: RedisClient) -> None:
        log = FailureLog(redis_client, _settings())
        log.record(_failure(target="first.example:443"))
        await log.flush()
        await asyncio.sleep(0.005)  # Redis's clock ranks them
        log.record(_failure(target="second.example:443", kind=FailureKind.UPSTREAM_REJECTED, upstream_status=407))
        await log.flush()

        rows = await redis_client.get_failures("project-1", ALL_KINDS)
        assert [r.fields["target"] for r in rows] == ["second.example:443", "first.example:443"]
        assert [r.cursor.kind for r in rows] == ["upstream_rejected", "upstream_timeout"]
        assert await redis_client.count_failures("project-1", ALL_KINDS) == 2
        assert await redis_client.count_failures("project-1", ["upstream_rejected"]) == 1
        assert "session_id" not in rows[0].fields  # empty fields are not written

    async def test_every_gateways_windows_add_up_in_one_example(self, redis_client: RedisClient) -> None:
        """The duplicates the Failures page showed: one failure, one row, however many gateways and windows saw it."""
        start = utc_now()
        gateways = [FailureLog(redis_client, _settings()) for _ in range(3)]
        for n, log in enumerate(gateways):
            for i in range(n + 1):
                log.record(_failure(session_id=f"s{n}", at=start + timedelta(seconds=n, milliseconds=i)))
            await log.flush()
            await log.flush()  # an empty window changes nothing

        (row,) = await redis_client.get_failures("project-1", ALL_KINDS)
        assert row.count == 6
        assert (row.first_ms, row.last_ms) == (_ms(start), _ms(start + timedelta(seconds=2, milliseconds=2)))
        assert row.latency_ms == 30000.0
        assert row.fields["session_id"] == "s0"

    async def test_each_kind_keeps_its_own_examples(self, redis_client: RedisClient) -> None:
        log = FailureLog(redis_client, _settings(failure_log_max_entries=3, failure_log_max_per_window=1000))
        log.record(_failure(kind=FailureKind.UPSTREAM_REJECTED, upstream_status=407))
        await log.flush()
        for i in range(10):
            log.record(_failure(target=f"host{i}.example:443"))
        await log.flush()

        kinds = [r.cursor.kind for r in await redis_client.get_failures("project-1", ALL_KINDS, count=50)]
        assert kinds.count("upstream_timeout") == 3
        assert kinds.count("upstream_rejected") == 1

    async def test_the_log_expires_after_the_retention(self, redis_client: RedisClient) -> None:
        log = FailureLog(redis_client, _settings(failure_log_retention_hours=2))
        log.record(_failure())
        await log.flush()
        ttl = await redis_client.client.ttl(FAILURE_LOG_KEY.format(project_id="project-1", kind="upstream_timeout"))
        assert 0 < ttl <= 7200

    async def test_counts_land_in_the_metrics_hashes(self, redis_client: RedisClient) -> None:
        log = FailureLog(redis_client, _settings())
        for _ in range(3):
            log.record(_failure(kind=FailureKind.UPSTREAM_REJECTED, upstream_status=407))
        log.record(_failure(connector_id=None, proxy_id=None, proxy=None, kind=FailureKind.NO_PROXY_AVAILABLE))
        await log.flush()

        counts = await _counted(redis_client)
        assert counts == {
            ("project-1", "connector-1", "upstream_rejected", 407): 3,
            ("project-1", None, "no_proxy_available", None): 1,
        }

    async def test_clear_drops_the_examples_but_not_the_counts(self, redis_client: RedisClient) -> None:
        log = FailureLog(redis_client, _settings())
        log.record(_failure())
        await log.flush()
        await redis_client.clear_failures("project-1", ALL_KINDS)
        assert await redis_client.get_failures("project-1", ALL_KINDS) == []
        assert await _counted(redis_client) != {}


class TestOutage:
    """A window Redis does not answer for is owed: sent again as it was, never lost to a blip, never counted twice."""

    async def test_a_window_redis_did_not_take_lands_with_the_one_counted_since(
        self, redis_client: RedisClient, outage: Outage
    ) -> None:
        log = FailureLog(redis_client, _settings())
        log.record(_failure(target="first.example:443"))
        outage.on = True
        with pytest.raises(ConnectionError):
            await log.flush()
        assert await _counted(redis_client) == {}
        log.record(_failure(target="second.example:443"))

        outage.on = False
        assert await log.flush() == 2 + 2

        targets = {r.fields["target"] for r in await redis_client.get_failures("project-1", ALL_KINDS)}
        assert targets == {"second.example:443", "first.example:443"}
        assert await _counted(redis_client) == {
            ("project-1", "connector-1", "upstream_timeout", None): 2
        }
        assert log.dropped == 0

    async def test_a_window_redis_applied_but_did_not_answer_for_lands_once(
        self, redis_client: RedisClient, outage: Outage
    ) -> None:
        """The reply lost on its way back: sent again, the window is known by its identity and not added twice."""
        log = FailureLog(redis_client, _settings())
        for _ in range(3):
            log.record(_failure())
        outage.on, outage.reply_lost = True, True
        with pytest.raises(ConnectionError):
            await log.flush()

        outage.on = False
        await log.flush()
        first, second = outage.sends
        assert second == first

        (row,) = await redis_client.get_failures("project-1", ALL_KINDS)
        assert row.count == 3
        assert await _counted(redis_client) == {
            ("project-1", "connector-1", "upstream_timeout", None): 3
        }

    async def test_failures_keep_collecting_under_the_cap_while_a_window_is_owed(
        self, redis_client: RedisClient, outage: Outage
    ) -> None:
        log = FailureLog(redis_client, _settings(failure_log_max_per_window=2))
        for i in range(5):
            log.record(_failure(target=f"early{i}.example:443"))
        outage.on = True
        with pytest.raises(ConnectionError):
            await log.flush()
        for i in range(5):
            log.record(_failure(target=f"late{i}.example:443"))
        with pytest.raises(ConnectionError):
            await log.flush()
        # Only what was owed went again; the second window waits behind it.
        assert outage.sends[1] == outage.sends[0]

        outage.on = False
        await log.flush()

        # Two windows of two examples each, every failure counted.
        assert await redis_client.count_failures("project-1", ALL_KINDS) == 4
        assert await _counted(redis_client) == {
            ("project-1", "connector-1", "upstream_timeout", None): 10
        }

    async def test_a_window_waits_while_what_is_owed_keeps_being_refused(
        self, redis_client: RedisClient, outage: Outage
    ) -> None:
        """Sent beside a part refused again, the window would take the part's place in what is owed, and lose it."""
        log = FailureLog(redis_client, _settings())
        log.record(_failure(target="first.example:443"))
        outage.refusals = 2
        assert await log.flush() == 0
        log.record(_failure(target="second.example:443"))
        assert await log.flush() == 0
        assert [len(parts) for parts in outage.sends] == [1, 1]

        assert await log.flush() == 2 + 2
        assert await redis_client.count_failures("project-1", ALL_KINDS) == 2
        assert await _counted(redis_client) == {
            ("project-1", "connector-1", "upstream_timeout", None): 2
        }

    async def test_a_part_redis_refused_to_run_goes_again_under_a_new_sequence(
        self, redis_client: RedisClient, outage: Outage
    ) -> None:
        """The script cache was flushed between two windows: Redis runs nothing of the part and says NOSCRIPT."""
        log = FailureLog(redis_client, _settings())
        log.record(_failure(target="first.example:443"))
        await log.flush()
        await redis_client.client.script_flush()
        log.record(_failure(target="second.example:443"))

        assert await log.flush() == 0
        assert await log.flush() == 2

        refused, resent = outage.sends[1:]
        assert (refused[0].keys, refused[0].args) == (resent[0].keys, resent[0].args)
        assert resent[0].id.sequence > refused[0].id.sequence
        assert await redis_client.count_failures("project-1", ALL_KINDS) == 2
        assert await _counted(redis_client) == {
            ("project-1", "connector-1", "upstream_timeout", None): 2
        }

    async def test_a_window_whose_script_failed_part_way_is_dropped_and_counted(
        self, redis_client: RedisClient, outage: Outage
    ) -> None:
        """Its mark moved before it wrote anything: sent again it would be skipped, and it may have written half."""
        count_key = ("project-1", "connector-1", "upstream_timeout", None)
        # A key of the wrong type where the window's count goes: the script fails after its examples.
        await redis_client.client.set(FAILURE_WINDOWS.key(count_key), "not a hash")
        log = FailureLog(redis_client, _settings())
        log.record(_failure())

        assert await log.flush() == 0
        # Its example and its count.
        assert log.dropped == 2
        assert await log.flush() == 0
        assert len(outage.sends) == 1

    async def test_one_send_at_a_time_so_no_window_overtakes_an_older_one(
        self, redis_client: RedisClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A newer window sent first would mark the older one applied, and Redis would skip it."""
        entered, released = asyncio.Event(), asyncio.Event()
        real = redis_client.send_batch

        async def slow_send(parts: list[BatchPart]) -> list[BatchReply]:
            if not entered.is_set():
                entered.set()
                await released.wait()
            return await real(parts)

        monkeypatch.setattr(redis_client, "send_batch", slow_send)
        log = FailureLog(redis_client, _settings())
        log.record(_failure(target="first.example:443"))
        first = asyncio.create_task(log.flush())
        await asyncio.wait_for(entered.wait(), 2)
        # The gateway stops while the loop's flush is on its way: its last flush waits for it.
        log.record(_failure(target="second.example:443"))
        last = asyncio.create_task(log.flush())
        await asyncio.sleep(0.05)
        assert not last.done()

        released.set()
        await asyncio.wait_for(asyncio.gather(first, last), 2)
        assert await redis_client.count_failures("project-1", ALL_KINDS) == 2
        assert await _counted(redis_client) == {
            ("project-1", "connector-1", "upstream_timeout", None): 2
        }

    async def test_the_loop_counts_a_window_redis_did_not_take_as_a_failed_cycle(
        self, redis_client: RedisClient, outage: Outage
    ) -> None:
        job_stats.reset()
        log = FailureLog(redis_client, _settings(), interval=0.02)
        log.record(_failure())
        outage.on = True
        try:
            async with running(log):
                await until(
                    lambda: (stats := job_stats.get(WorkerName.FAILURE_LOG_PUBLISHER)) is not None and stats.failures >= 2
                )
                outage.on = False
                await until(lambda: log.owed == 0 and len(outage.sends) >= 3)
        finally:
            job_stats.reset()
        assert await _counted(redis_client) == {
            ("project-1", "connector-1", "upstream_timeout", None): 1
        }


    async def test_a_stop_sends_the_window_once_more(self, redis_client: RedisClient) -> None:
        """The gateway stops its loops once its listeners are closed: what the last seconds failed still lands."""
        log = FailureLog(redis_client, _settings())
        task = asyncio.create_task(log.run())
        await asyncio.sleep(0.01)
        log.record(_failure())

        await log.stop()

        await asyncio.wait_for(task, 1)
        assert await redis_client.count_failures("project-1", ALL_KINDS) == 1
        assert await _counted(redis_client) == {("project-1", "connector-1", "upstream_timeout", None): 1}

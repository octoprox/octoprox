# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The metrics models' own reads: a range's whole days, a window's totals, and one host among those a search matched."""

from __future__ import annotations

from datetime import datetime

import pytest

from api.core.stats import MetricDelta
from api.models.metrics import (
    HostMetrics,
    HostsResponse,
    HostsTotals,
    MetricsRange,
    WindowTotals,
    whole_days,
)


@pytest.mark.parametrize(
    ("window", "days"), [("1h", 1), ("6h", 1), ("24h", 1), ("7d", 7), ("30d", 30)]
)
def test_a_range_covers_at_least_one_whole_day(window: MetricsRange, days: int) -> None:
    assert whole_days(window) == days


def test_a_window_s_totals_carry_its_rate_and_latency() -> None:
    since, until = datetime(2026, 11, 27, 9), datetime(2026, 11, 27, 10)
    counters = MetricDelta(
        request_count=3, success_count=2, failure_count=1, latency_sum_ms=301.0, bytes_sent=7
    )

    totals = WindowTotals.of(since, until, counters)

    assert (totals.since, totals.until, totals.request_count, totals.failure_count) == (
        since,
        until,
        3,
        1,
    )
    assert (totals.success_rate, totals.avg_latency_ms, totals.bytes_sent) == (66.67, 150.5, 7)
    assert WindowTotals.of(since, until, MetricDelta()).success_rate == 0.0


def _host(name: str) -> HostMetrics:
    return HostMetrics(
        host=name,
        request_count=1,
        success_count=1,
        failure_count=0,
        avg_latency_ms=1.0,
        bytes_sent=0,
        bytes_received=0,
        request_share=50.0,
        bytes_share=50.0,
        connectors=[],
    )


class TestHost:
    def test_the_site_itself_rather_than_a_longer_host_the_search_matched(self) -> None:
        totals = HostsTotals(
            host_count=2,
            request_count=2,
            success_count=2,
            failure_count=0,
            avg_latency_ms=1.0,
            bytes_sent=0,
            bytes_received=0,
        )
        hosts = HostsResponse(
            range="24h",
            since=datetime(2026, 11, 26),
            enabled=True,
            limit=10,
            totals=totals,
            connectors=[],
            hosts=[_host("api.shop.example"), _host("shop.example")],
        )

        found = hosts.host(" Shop.Example ")

        assert found is not None and found.host == "shop.example"
        assert hosts.host("example") is None
        assert hosts.host(None) is None

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""A failure example matches a connector, a host and a place the way an assistant names them."""

from __future__ import annotations

from typing import Any

import pytest

from api.models.failures import FailureRecord


def _record(**fields: Any) -> FailureRecord:
    return FailureRecord(
        id="upstream_timeout:ab12",
        kind="upstream_timeout",
        status=504,
        message="timed out",
        count=1,
        first_at="2026-11-27T10:00:00",
        last_at="2026-11-27T10:00:00",
        **fields,
    )


class TestMatches:
    def test_nothing_asked_matches_anything(self) -> None:
        assert _record().matches(None, None, None)

    def test_the_connector_is_its_id(self) -> None:
        record = _record(connector_id="c1")

        assert record.matches("c1", None, None)
        assert not record.matches("c2", None, None)
        assert not _record().matches("c1", None, None)

    @pytest.mark.parametrize(
        ("target", "host"),
        [
            ("shop.example:443", "shop.example"),
            ("shop.example:443", "SHOP.Example:8443"),
            ("https://shop.example/cart", "shop.example"),
            ("shop.example:443", "https://shop.example/cart?x=1"),
            ("[2001:db8::1]:443", "2001:DB8:0::1"),
            ("10.0.0.1:8080", "10.0.0.1"),
        ],
    )
    def test_a_host_matches_in_any_case_and_without_its_port(self, target: str, host: str) -> None:
        assert _record(target=target).matches(None, host, None)

    @pytest.mark.parametrize(
        ("target", "host"), [("shop.example:443", "www.shop.example"), (None, "shop.example")]
    )
    def test_another_host_or_none_does_not_match(self, target: str | None, host: str) -> None:
        assert not _record(target=target).matches(None, host, None)

    def test_a_host_that_cannot_be_read_matches_nothing(self) -> None:
        assert not _record(target="[::1").matches(None, "[::1", None)

    def test_a_place_matches_itself_and_the_places_within_it(self) -> None:
        assert _record(location="US/NY/new_york").matches(None, None, "us")
        assert _record(location="US/NY/new_york").matches(None, None, "US/NY")
        assert _record(location="US").matches(None, None, "US")
        assert not _record(location="US").matches(None, None, "US/NY")
        assert not _record(location="GB").matches(None, None, "US")
        assert not _record().matches(None, None, "US")

    def test_every_filter_must_hold(self) -> None:
        record = _record(connector_id="c1", target="shop.example:443", location="US/CA")

        assert record.matches("c1", "shop.example", "US")
        assert not record.matches("c1", "shop.example", "GB")

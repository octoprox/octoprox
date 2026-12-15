# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Alt-Svc memory: which ``h3`` alternative an echo origin advertised, and for how long (RFC 7838)."""

from __future__ import annotations

import pytest

from api.geo.alt_svc import DEFAULT_MAX_AGE, AltSvcMemory

ECHO = "https://echo.example.com/echo"


def _learnt(header: str | None, url: str = ECHO) -> tuple[str, int] | None:
    memory = AltSvcMemory()
    memory.learn(url, header, now=100.0)
    return memory.h3_authority(url, now=100.0)


class TestLearn:
    def test_an_h3_alternative_lasts_its_max_age(self) -> None:
        memory = AltSvcMemory()
        memory.learn(ECHO, 'h3=":8443"; ma=3600', now=100.0)

        # An empty host is the origin's.
        assert memory.h3_authority(ECHO, now=3699.9) == ("echo.example.com", 8443)
        assert memory.h3_authority(ECHO, now=3700.0) is None

    def test_without_a_max_age_it_lasts_a_day(self) -> None:
        memory = AltSvcMemory()
        memory.learn(ECHO, 'h3=":443"', now=0.0)

        assert memory.h3_authority(ECHO, now=DEFAULT_MAX_AGE - 1) == ("echo.example.com", 443)
        assert memory.h3_authority(ECHO, now=DEFAULT_MAX_AGE) is None
        assert DEFAULT_MAX_AGE == 86400

    @pytest.mark.parametrize(
        ("header", "authority"),
        [
            # Only h3: drafts and other protocols are passed over, and the first h3 is taken.
            (
                'h3-29=":443"; ma=60, h2=":443", h3="alt.example.com:8443"; ma=60',
                ("alt.example.com", 8443),
            ),
            ('h3=":443", h3="alt.example.com:8443"', ("echo.example.com", 443)),
            # Quoted strings may hold commas, semicolons and escapes; parameters after ma are ignored.
            (
                'x="a,b;c\\"d", h3 = "[2001:DB8::1]:8443" ; persist=1; ma="10"',
                ("2001:db8::1", 8443),
            ),
            ('h3="ALT.Example.com:443"', ("alt.example.com", 443)),
            # An h3 alternative without a valid port is passed over for the next one.
            (
                'h3="alt.example.com", h3=":0", h3=":70000", h3=":８443", h3=":9443"',
                ("echo.example.com", 9443),
            ),
            # So is a host no SOCKS5 header can name, which the relay check could not reach.
            (
                f'h3=".alt.example.com:443", h3="a..b:443", h3="{"x" * 64}.example.com:443", h3=":9443"',
                ("echo.example.com", 9443),
            ),
        ],
    )
    def test_keeps_the_first_usable_h3_alternative(
        self, header: str, authority: tuple[str, int]
    ) -> None:
        assert _learnt(header) == authority

    @pytest.mark.parametrize("ma", ["soon", "-5", "1.5", "²"])
    def test_a_max_age_that_is_not_delta_seconds_is_ignored(self, ma: str) -> None:
        memory = AltSvcMemory()
        memory.learn(ECHO, f'h3=":443"; ma={ma}', now=0.0)

        assert memory.h3_authority(ECHO, now=DEFAULT_MAX_AGE - 1) is not None

    def test_a_max_age_of_nothing_is_already_stale(self) -> None:
        assert _learnt('h3=":443"; ma=0') is None

    @pytest.mark.parametrize("header", ["clear", 'h3-29=":443"', 'h2=":443"; ma=60', "garbage"])
    def test_each_header_replaces_what_the_origin_advertised_before(self, header: str) -> None:
        """``clear``, or a header with no usable h3 alternative, forgets it (RFC 7838 section 3)."""
        memory = AltSvcMemory()
        memory.learn(ECHO, 'h3=":443"; ma=3600', now=0.0)

        memory.learn(ECHO, header, now=1.0)

        assert memory.h3_authority(ECHO, now=1.0) is None

    @pytest.mark.parametrize("header", [None, "", "  "])
    def test_an_answer_without_alt_svc_changes_nothing(self, header: str | None) -> None:
        memory = AltSvcMemory()
        memory.learn(ECHO, 'h3=":443"; ma=3600', now=0.0)

        memory.learn(ECHO, header, now=1.0)

        assert memory.h3_authority(ECHO, now=1.0) == ("echo.example.com", 443)


class TestOrigins:
    def test_the_key_is_the_origin_not_the_path_or_query(self) -> None:
        memory = AltSvcMemory()
        memory.learn("https://Echo.Example.com/echo?nonce=1", 'h3=":8443"', now=0.0)

        assert memory.h3_authority("https://echo.example.com:443/other", now=1.0) == (
            "echo.example.com",
            8443,
        )
        # Another port, or another host, is another origin: a changed echo URL starts afresh.
        assert memory.h3_authority("https://echo.example.com:8080/echo", now=1.0) is None
        assert memory.h3_authority("https://other.example.com/echo", now=1.0) is None

    @pytest.mark.parametrize(
        "url",
        [
            "http://echo.example.com/echo",
            "echo.example.com/echo",
            "https:///echo",
            "https://echo.example.com:x/",
        ],
    )
    def test_only_https_origins_are_kept(self, url: str) -> None:
        """HTTP/3 runs over TLS: an http echo is never checked over it."""
        assert _learnt('h3=":443"', url=url) is None

    def test_origins_are_remembered_apart(self) -> None:
        memory = AltSvcMemory()
        memory.learn(ECHO, 'h3=":8443"', now=0.0)
        memory.learn("https://other.example.com/echo", 'h3=":9443"', now=0.0)
        memory.learn("https://other.example.com/echo", "clear", now=1.0)

        assert memory.h3_authority(ECHO, now=1.0) == ("echo.example.com", 8443)
        assert memory.h3_authority("https://other.example.com/echo", now=1.0) is None

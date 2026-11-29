# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""A Connect answer narrowed to the country its username asks for, and its proxy host filled from the public URL."""

from __future__ import annotations

from api.models.connect import ConnectEndpoint, ConnectInfo, ConnectLocation, ConnectPlace

PLACES = [
    ConnectPlace(country="US", state="NY", city="new_york", proxies=2),
    ConnectPlace(country="GB", state="ENG", city="london", proxies=1),
    ConnectPlace(country="US", state="CA", city=None, proxies=3),
]


def _info(location: ConnectLocation | None, endpoint: ConnectEndpoint | None = None) -> ConnectInfo:
    return ConnectInfo(
        endpoint=endpoint or ConnectEndpoint(scheme="http", host=None, port=8080),
        username="shop",
        sessid=None,
        location=location,
        error=None,
        routes=[],
        countries=["GB", "US"],
        any_country=False,
        places=PLACES,
    )


def test_the_places_of_the_asked_country_alone() -> None:
    narrowed = _info(ConnectLocation(country="US", state=None, city=None)).narrowed()

    assert [(place.state, place.proxies) for place in narrowed.places] == [("NY", 2), ("CA", 3)]
    assert narrowed.countries == ["GB", "US"]


def test_no_places_without_a_country() -> None:
    assert _info(None).narrowed().places == []
    assert _info(ConnectLocation(country=None, state="NY", city=None)).narrowed().places == []


def test_a_missing_proxy_host_is_the_public_url_s_host_name_on_the_proxy_s_port() -> None:
    hosted = _info(None).hosted_at("https://Octoprox.example.com:8443")

    assert hosted.endpoint == ConnectEndpoint(scheme="http", host="octoprox.example.com", port=8080)
    assert hosted.username == "shop"


def test_a_set_proxy_host_or_an_unset_public_url_changes_nothing() -> None:
    configured = ConnectEndpoint(scheme="https", host="proxy.example.com", port=None)

    assert _info(None, configured).hosted_at("https://octoprox.example.com").endpoint == configured
    assert _info(None).hosted_at("").endpoint.host is None

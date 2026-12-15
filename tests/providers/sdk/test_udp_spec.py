# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The ``udp`` block of a descriptor's proxy type: where the vendor relays UDP for HTTP/3, on session types only.

Its port is a number or a template, as the type's own port is, rendered for each connector with the connector's and
credential's values; the suffix may be a template too.
"""

import json
from typing import Any

import pytest
from pydantic import ValidationError

from api.providers.sdk.descriptor import ProviderDescriptor, ProxyTypeSpec, UdpRelay, UdpSpec
from api.providers.sdk.provider import DescriptorProvider, SdkRuntime
from tests.providers.sdk.conftest import TEST_POLICY, make_connector, make_credential

SESSION: dict[str, Any] = {
    "key": "residential",
    "label": "Residential",
    "mode": "session",
    "host": "gw.example.com",
    "port": 7777,
    "username": {"parts": [{"text": "{credential.username}"}, {"text": "session-{session_id}"}]},
    "password": "{credential.password}",
}
PORT: dict[str, Any] = {**SESSION, "key": "isp", "label": "ISP", "mode": "port"}
LIST: dict[str, Any] = {
    "key": "datacenter",
    "label": "Datacenter",
    "mode": "list",
    "list": {"call": {"url": "https://api.example.com/proxies"}, "host": "ip", "port": "port"},
}


class TestOnAProxyType:
    def test_a_session_type_takes_a_port_and_an_optional_suffix(self) -> None:
        assert ProxyTypeSpec(**SESSION).udp is None
        assert ProxyTypeSpec(**SESSION, udp={"port": 1080}).udp == UdpSpec(port=1080)
        spec = ProxyTypeSpec(**SESSION, udp={"port": 12000, "username_suffix": "-requireUdp-true"})
        assert spec.udp == UdpSpec(port=12000, username_suffix="-requireUdp-true")

    @pytest.mark.parametrize("ptype", [PORT, LIST], ids=["port", "list"])
    def test_a_port_or_list_type_is_refused(self, ptype: dict[str, Any]) -> None:
        """Each proxy of such a type is its own exit, which one UDP port cannot reach."""
        with pytest.raises(ValidationError, match="udp only applies to session mode"):
            ProxyTypeSpec(**ptype, udp={"port": 1080})

    @pytest.mark.parametrize(
        "udp",
        [
            {"port": 0},
            {"port": 65536},
            {"port": "socks"},
            {"username_suffix": "-udp"},
            {"port": 1080, "host": "udp.example.com"},
            {"port": 1080, "username_suffix": "x" * 256},
            {"port": 1080, "username_suffix": "é" * 128},
        ],
    )
    def test_a_port_out_of_range_an_unknown_key_or_a_suffix_past_a_socks_username_is_refused(
        self, udp: dict[str, object]
    ) -> None:
        with pytest.raises(ValidationError):
            ProxyTypeSpec(**SESSION, udp=udp)

    def test_a_blank_suffix_is_none(self) -> None:
        assert UdpSpec(port=1080, username_suffix="  ").username_suffix is None

    def test_a_port_template_or_a_number_spelled_out_is_taken(self) -> None:
        spec = UdpSpec(
            port=" {connector.udp_port|or:1080} ", username_suffix="-{connector.udp_flag}"
        )
        assert (spec.port, spec.port_template, spec.username_suffix) == (
            "{connector.udp_port|or:1080}",
            "{connector.udp_port|or:1080}",
            "-{connector.udp_flag}",
        )
        assert (UdpSpec(port=" 1080 ").port, UdpSpec(port=1080).port_template) == (1080, None)

    @pytest.mark.parametrize(
        "port",
        [
            1080,
            " 1080 ",
            "{connector.udp_port|or:1080}",
            "{unknown.key}",
            0,
            65536,
            "70000",
            "socks",
            "",
        ],
    )
    def test_the_port_takes_what_the_type_port_takes(self, port: object) -> None:
        """Literal ranges, templates and namespaces are judged as for the type's own port, which checks no namespace."""
        try:
            expected: object = ProxyTypeSpec(**{**SESSION, "port": port}).port
        except ValidationError:
            expected = ValidationError
        try:
            given: object = UdpSpec(port=port).port  # type: ignore[arg-type]
        except ValidationError:
            given = ValidationError
        assert given == expected


class TestDump:
    """Nodes before 7.1.0 refuse a proxy type with a key they do not know, so a type without udp dumps without it."""

    def test_a_descriptor_without_udp_dumps_no_udp_key(self) -> None:
        descriptor = ProviderDescriptor(id="vendor", name="Vendor", proxy_types=[SESSION])

        [stored] = descriptor.model_dump(mode="json", by_alias=True)["proxy_types"]
        [answered] = json.loads(descriptor.model_dump_json(by_alias=True))["proxy_types"]
        assert ("udp" in stored, "udp" in answered) == (False, False)

    @pytest.mark.parametrize(
        "udp",
        [
            {"port": 1080, "username_suffix": "-udp"},
            {"port": "{connector.udp_port|or:1080}", "username_suffix": None},
        ],
    )
    def test_a_descriptor_with_udp_keeps_it(self, udp: dict[str, object]) -> None:
        descriptor = ProviderDescriptor(
            id="vendor", name="Vendor", proxy_types=[{**SESSION, "udp": udp}]
        )

        dumped = descriptor.model_dump(mode="json", by_alias=True)
        assert dumped["proxy_types"][0]["udp"] == udp
        assert ProviderDescriptor.model_validate(dumped) == descriptor


def _provider(
    udp: dict[str, Any] | None, connector: dict[str, object] | None = None
) -> DescriptorProvider:
    """A connector of a vendor whose session type declares ``udp`` (None: no relay) and whose connectors take a UDP port
    and flag."""
    descriptor = ProviderDescriptor(
        id="vendor",
        name="Vendor",
        credential_fields=[
            {"key": "username", "label": "U"},
            {"key": "password", "label": "P", "secret": True},
        ],
        connector_fields=[
            {"key": "udp_port", "label": "UDP port", "type": "number", "default": 1080},
            {"key": "udp_flag", "label": "UDP flag"},
        ],
        proxy_types=[{**SESSION, **({"udp": udp} if udp is not None else {})}],
    )
    return DescriptorProvider(
        descriptor,
        make_connector("vendor", {"num_proxies": 1, **(connector or {})}),
        make_credential("vendor", {"username": "alice", "password": "s3cret"}),
        SdkRuntime(egress_policy=TEST_POLICY),
    )


class TestRenderedForAConnector:
    def test_a_literal_relay_is_the_same_for_every_connector(self) -> None:
        relay = _provider(
            {"port": 12000, "username_suffix": "-requireUdp-true"}, {"udp_port": 5}
        ).udp_relay()
        assert relay == UdpRelay(port=12000, username_suffix="-requireUdp-true")

    def test_the_template_default_until_the_connector_gives_its_own_port(self) -> None:
        udp = {"port": "{connector.udp_port|or:1080}", "username_suffix": "{connector.udp_flag}"}
        assert _provider(udp).udp_relay() == UdpRelay(port=1080)
        assert _provider(udp, {"udp_port": 10800, "udp_flag": " -udp "}).udp_relay() == UdpRelay(
            port=10800, username_suffix="-udp"
        )
        spelled_out = _provider({"port": "{connector.udp_port|or:1080}"}, {"udp_port": "2080"})
        assert spelled_out.udp_relay() == UdpRelay(port=2080)

    def test_a_type_without_udp_renders_none(self) -> None:
        assert _provider(None, {"udp_port": 10800}).udp_relay() is None

    @pytest.mark.parametrize(
        ("connector", "rendered"),
        [
            ({"udp_port": 70000}, "70000"),
            ({"udp_port": 0}, "0"),
            ({"udp_port": "socks"}, "socks"),
            ({"udp_port": 1.5}, "1.5"),
            ({}, ""),
        ],
    )
    def test_a_value_that_is_no_port_is_refused_in_plain_words(
        self, connector: dict[str, object], rendered: str
    ) -> None:
        provider = _provider({"port": "{connector.udp_port}"}, connector)
        with pytest.raises(ValueError) as refused:
            provider.udp_relay()
        assert (
            str(refused.value)
            == f"the UDP port renders to '{rendered}', not a port from 1 to 65535"
        )

    def test_a_suffix_past_a_socks_username_is_refused(self) -> None:
        provider = _provider(
            {"port": 1080, "username_suffix": "{connector.udp_flag}"}, {"udp_flag": "x" * 256}
        )
        with pytest.raises(ValueError, match="more than the 255 bytes a SOCKS5 username holds"):
            provider.udp_relay()


class TestVendorUsername:
    def test_the_session_username_takes_the_suffix(self) -> None:
        assert UdpRelay(port=1080).vendor_username("user-sessid-1") == "user-sessid-1"
        assert (
            UdpRelay(port=12000, username_suffix="-requireUdp-true").vendor_username("u-1")
            == "u-1-requireUdp-true"
        )

    def test_a_username_past_255_bytes_is_refused(self) -> None:
        udp = UdpRelay(port=1080, username_suffix="-udp")

        assert len(udp.vendor_username("u" * 251).encode()) == 255
        with pytest.raises(ValueError, match="longer than 255 bytes"):
            udp.vendor_username("u" * 252)

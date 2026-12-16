# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Session-mode provisioning through the built-in descriptors (Oxylabs, IPRoyal, NetNut)."""

import re

import pytest

from api.models.proxy import Proxy, ProxyProtocol, ProxyStatus
from api.providers.sdk.descriptor import ProviderDescriptor
from api.providers.sdk.provider import DescriptorProvider, SdkRuntime
from api.providers.sdk.strategies import META_TYPE_KEYS, META_TYPE_TAGS
from tests.providers.sdk.conftest import (
    TEST_POLICY,
    edited_products,
    make_connector,
    make_credential,
    products,
)


@pytest.fixture
def runtime() -> SdkRuntime:
    return SdkRuntime(egress_policy=TEST_POLICY)


class TestOxylabsResidential:
    def _provider(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime, connector_config: dict[str, object]) -> DescriptorProvider:
        credential = make_credential("oxylabs", {"proxy_type": "residential", "username": "alice", "password": "pw"})
        connector = make_connector("oxylabs", connector_config)
        return DescriptorProvider(builtins["oxylabs"], connector, credential, runtime)

    async def test_creates_session_proxies_with_placeholders(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        provider = self._provider(builtins, runtime, {"num_proxies": 3, "country_code": "US", "session_duration_minutes": 10})
        to_add, to_remove = await provider.sync_proxies([])
        assert to_remove == [] and len(to_add) == 3
        for proxy in to_add:
            assert proxy.host == "pr.oxylabs.io" and proxy.port == 7777
            assert proxy.protocol == ProxyProtocol.HTTP
            assert proxy.status == ProxyStatus.HEALTHY
            assert proxy.password == "{password}"  # secret stays a runtime placeholder
            assert re.fullmatch(r"customer-alice-cc-US-sessid-[a-z0-9]{12}-sesstime-10", proxy.username or "")
            assert proxy.metadata["provider"] == "oxylabs"
            assert proxy.metadata["proxy_type"] == "residential"
            assert proxy.metadata["session_id"] in (proxy.username or "")
            assert proxy.tags == ["oxylabs", "residential"]
        assert len({p.metadata["session_id"] for p in to_add}) == 3

    async def test_slots_keep_random_ids(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        """A fresh session is a new exit, not the slot it replaces: an ID derived from the slot would hand it the old
        one's quarantine, health and verdicts."""
        provider = self._provider(builtins, runtime, {"num_proxies": 2})
        first, _ = await provider.sync_proxies([])
        second, _ = await provider.sync_proxies([])
        assert not {p.id for p in first} & {p.id for p in second}

    async def test_country_is_omitted_when_unset(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        provider = self._provider(builtins, runtime, {"num_proxies": 1})
        to_add, _ = await provider.sync_proxies([])
        assert re.fullmatch(r"customer-alice-sessid-[a-z0-9]{12}", to_add[0].username or "")

    async def test_scales_down_unhealthy_first(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        provider = self._provider(builtins, runtime, {"num_proxies": 1})
        existing = [
            Proxy(id="healthy", host="pr.oxylabs.io", port=7777, connector_id="conn-1", status=ProxyStatus.HEALTHY),
            Proxy(id="sick", host="pr.oxylabs.io", port=7777, connector_id="conn-1", status=ProxyStatus.UNHEALTHY),
            Proxy(id="unknown", host="pr.oxylabs.io", port=7777, connector_id="conn-1", status=ProxyStatus.UNKNOWN),
        ]
        to_add, to_remove = await provider.sync_proxies(existing)
        assert to_add == []
        assert set(to_remove) == {"sick", "unknown"}

    async def test_legacy_rows_are_adopted_and_rendered_as_built_now(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        """Proxies created by the old OxylabsProvider count as existing slots, and a refresh renders them as built now."""
        provider = self._provider(builtins, runtime, {"num_proxies": 2, "country_code": "US"})
        legacy = [
            Proxy(host="pr.oxylabs.io", port=7777, username="customer-{username}-cc-US-sessid-abc", password="{password}",
                  connector_id="conn-1", status=ProxyStatus.HEALTHY, metadata={"session_id": "abc", "proxy_type": "residential"}),
            Proxy(host="pr.oxylabs.io", port=7777, username="customer-{username}-cc-US-sessid-def", password="{password}",
                  connector_id="conn-1", status=ProxyStatus.HEALTHY, metadata={"session_id": "def", "proxy_type": "residential"}),
        ]
        ids = [proxy.id for proxy in legacy]
        assert await provider.sync_proxies(legacy) == ([], [])
        changed, removed = await provider.refresh_ips(legacy)
        assert changed == legacy and removed == [] and [proxy.id for proxy in legacy] == ids
        assert [proxy.username for proxy in legacy] == ["customer-alice-cc-US-sessid-abc", "customer-alice-cc-US-sessid-def"]
        assert all(proxy.tags == ["oxylabs", "residential"] for proxy in legacy)
        assert await provider.refresh_ips(legacy) == ([], [])

    async def test_requires_credential(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        with pytest.raises(ValueError, match="requires a credential"):
            DescriptorProvider(builtins["oxylabs"], make_connector("oxylabs", {}), None, runtime)


class TestPoolFollowsTheSettings:
    """A refresh renders each slot again from the current settings, in place: its ID, session and runtime keys stay."""

    async def test_a_product_switch_rewrites_every_slot(self, runtime: SdkRuntime) -> None:
        slots, _ = await products(runtime, "web", num_proxies=2).sync_proxies([])
        slots[0].metadata.update({"country": "GB", "vendor_country": "GB"})
        before = [(proxy.id, proxy.metadata["session_id"]) for proxy in slots]
        switched = products(runtime, "socks", num_proxies=2)

        changed, removed = await switched.refresh_ips(slots)

        assert changed == slots and removed == []
        assert [(proxy.id, proxy.metadata["session_id"]) for proxy in slots] == before
        for proxy, (_, session_id) in zip(slots, before, strict=True):
            assert (proxy.protocol, proxy.host, proxy.port) == (ProxyProtocol.SOCKS5, "socks.example", 1080)
            assert (proxy.username, proxy.password, proxy.tags) == (f"alice-socks-{session_id}", "{password}", ["socks"])
            # The type's keys follow it, the web product's own key goes with it.
            assert (proxy.metadata["proxy_type"], proxy.metadata["tier"]) == ("socks", "socks")
            assert "plan" not in proxy.metadata
        assert (slots[0].metadata["country"], slots[0].metadata["vendor_country"]) == ("GB", "GB")
        assert await switched.sync_proxies(slots) == ([], [])

    async def test_a_gateway_edit_moves_every_slot_and_a_stable_pool_reports_nothing(self, runtime: SdkRuntime) -> None:
        slots, _ = await products(runtime, "web", num_proxies=2).sync_proxies([])
        assert await products(runtime, "web", num_proxies=2).refresh_ips(slots) == ([], [])
        usernames = [proxy.username for proxy in slots]
        edited = products(runtime, "web", num_proxies=2, gateway="eu.web.example", gateway_port="8100")

        changed, removed = await edited.refresh_ips(slots)

        assert changed == slots and removed == []
        assert [(proxy.host, proxy.port) for proxy in slots] == [("eu.web.example", 8100)] * 2
        assert [proxy.username for proxy in slots] == usernames
        assert await edited.refresh_ips(slots) == ([], [])

    async def test_tags_set_by_hand_stay_and_only_the_types_own_tags_follow_it(self, runtime: SdkRuntime) -> None:
        (slot,), _ = await products(runtime, "web").sync_proxies([])
        slot.tags = ["ops", *slot.tags]
        assert await products(runtime, "web").refresh_ips([slot]) == ([], [])

        changed, _ = await products(runtime, "socks").refresh_ips([slot])

        assert changed == [slot] and slot.tags == ["ops", "socks"]

    async def test_a_yaml_edit_takes_back_the_metadata_key_and_tag_it_removes(self, runtime: SdkRuntime) -> None:
        """The type keeps its key, so only the record on each row says what it rendered there before."""
        beta = edited_products("web", tags=["web", "beta"], metadata={"plan": "web", "channel": "beta"})
        slots, _ = await products(runtime, "web", beta, num_proxies=2).sync_proxies([])
        assert all((p.metadata[META_TYPE_KEYS], p.metadata[META_TYPE_TAGS]) == (["channel", "plan"], ["beta", "web"]) for p in slots)
        slots[0].tags.append("ops")
        slots[0].metadata.update({"country": "GB", "vendor_country": "GB"})
        edited = products(runtime, "web", num_proxies=2)

        changed, removed = await edited.refresh_ips(slots)

        assert changed == slots and removed == []
        assert [p.tags for p in slots] == [["web", "ops"], ["web"]]
        for proxy in slots:
            assert "channel" not in proxy.metadata and proxy.metadata["plan"] == "web"
            assert (proxy.metadata[META_TYPE_KEYS], proxy.metadata[META_TYPE_TAGS]) == (["plan"], ["web"])
        assert (slots[0].metadata["country"], slots[0].metadata["vendor_country"]) == ("GB", "GB")
        assert await edited.refresh_ips(slots) == ([], [])

    async def test_a_tag_set_by_hand_stays_when_the_type_that_took_it_up_drops_it(self, runtime: SdkRuntime) -> None:
        (slot,), _ = await products(runtime, "web").sync_proxies([])
        slot.tags.append("fast")

        assert await products(runtime, "web", edited_products("web", tags=["web", "fast"])).refresh_ips([slot]) == ([], [])
        assert await products(runtime, "web").refresh_ips([slot]) == ([], [])
        assert slot.tags == ["web", "fast"] and slot.metadata[META_TYPE_TAGS] == ["web"]

    async def test_a_row_from_before_the_record_gets_it_once(self, runtime: SdkRuntime) -> None:
        """Until then the type the row names says what is the type's; a row with its record up to date reports nothing."""
        rows, _ = await products(runtime, "web", num_proxies=2).sync_proxies([])
        for proxy in rows:
            del proxy.metadata[META_TYPE_KEYS], proxy.metadata[META_TYPE_TAGS]
            proxy.tags.append("ops")
        same, switched = [proxy.model_copy(deep=True) for proxy in rows]

        assert await products(runtime, "web", num_proxies=2).refresh_ips([same]) == ([same], [])
        assert (same.metadata[META_TYPE_KEYS], same.metadata[META_TYPE_TAGS], same.tags) == (["plan"], ["web"], ["web", "ops"])
        assert await products(runtime, "web", num_proxies=2).refresh_ips([same]) == ([], [])

        socks = products(runtime, "socks", num_proxies=2)
        assert await socks.refresh_ips([switched]) == ([switched], [])
        assert (switched.tags, "plan" in switched.metadata, switched.metadata["tier"]) == (["ops", "socks"], False, "socks")
        assert (switched.metadata[META_TYPE_KEYS], switched.metadata[META_TYPE_TAGS]) == (["tier"], ["socks"])
        assert await socks.refresh_ips([switched]) == ([], [])

    @pytest.mark.parametrize("named", [{"proxy_type": "gone"}, {}], ids=["gone type", "no type"])
    async def test_a_row_from_before_the_record_naming_no_known_type_is_taken_as_the_current_type(
        self, runtime: SdkRuntime, named: dict[str, str]
    ) -> None:
        """Its record claims the current type's tags, so a later switch takes them back as on any other row."""
        (row,), _ = await products(runtime, "web").sync_proxies([])
        del row.metadata[META_TYPE_KEYS], row.metadata[META_TYPE_TAGS], row.metadata["proxy_type"]
        row.metadata.update(named)

        assert await products(runtime, "web").refresh_ips([row]) == ([row], [])
        assert (row.tags, row.metadata["proxy_type"], row.metadata[META_TYPE_TAGS]) == (["web"], "web", ["web"])
        assert await products(runtime, "socks").refresh_ips([row]) == ([row], [])
        assert row.tags == ["socks"]

    async def test_each_country_group_renders_its_own_country(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        credential = make_credential("oxylabs", {"proxy_type": "residential", "username": "alice", "password": "pw"})
        config: dict[str, object] = {"num_proxies": 1, "country_code": ["US", "DE"]}
        slots, _ = await DescriptorProvider(builtins["oxylabs"], make_connector("oxylabs", config), credential, runtime).sync_proxies([])
        mobile = make_credential("oxylabs", {"proxy_type": "mobile", "username": "alice", "password": "pw"})
        provider = DescriptorProvider(builtins["oxylabs"], make_connector("oxylabs", config), mobile, runtime)

        changed, _ = await provider.refresh_ips(slots)

        assert changed == slots
        for proxy in slots:
            country, session_id = proxy.metadata["geo"], proxy.metadata["session_id"]
            assert proxy.username == f"customer-alice-cc-{country}-sessid-{session_id}"
            assert (proxy.metadata["proxy_type"], proxy.metadata["country_code"], proxy.tags) == ("mobile", country, ["oxylabs", "mobile"])


class TestPasswordEncodedProviders:
    async def test_iproyal_encodes_targeting_in_password(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        credential = make_credential("iproyal", {"username": "royal", "password": "pw"})
        connector = make_connector("iproyal", {"num_proxies": 1, "country_code": "GB", "session_lifetime": "30m"})
        provider = DescriptorProvider(builtins["iproyal"], connector, credential, runtime)
        to_add, _ = await provider.sync_proxies([])
        proxy = to_add[0]
        assert proxy.host == "geo.iproyal.com" and proxy.port == 12321
        assert proxy.username == "royal"
        assert re.fullmatch(r"\{password\}_country-gb_session-[a-z0-9]{8}_lifetime-30m", proxy.password or "")

    async def test_iproyal_uses_selected_entry_node(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        credential = make_credential("iproyal", {"username": "royal", "password": "pw", "api_token": "t"})
        connector = make_connector("iproyal", {"num_proxies": 1, "entry_node": "proxy.iproyal.com"})
        provider = DescriptorProvider(builtins["iproyal"], connector, credential, runtime)
        to_add, _ = await provider.sync_proxies([])
        assert to_add[0].host == "proxy.iproyal.com"

    async def test_netnut_defaults_country_to_any(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        credential = make_credential("netnut", {"username": "nn", "password": "pw"})
        provider = DescriptorProvider(builtins["netnut"], make_connector("netnut", {"num_proxies": 1}), credential, runtime)
        to_add, _ = await provider.sync_proxies([])
        assert re.fullmatch(r"nn-res-any-sid-[1-9][0-9]{7}", to_add[0].username or "")
        provider = DescriptorProvider(
            builtins["netnut"], make_connector("netnut", {"num_proxies": 1, "country_code": "DE"}), credential, runtime
        )
        to_add, _ = await provider.sync_proxies([])
        assert (to_add[0].username or "").startswith("nn-res-de-sid-")

    async def test_netnut_product_tokens(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        for proxy_type, token in (("static_residential", "stc"), ("mobile", "mob"), ("datacenter", "dc")):
            credential = make_credential("netnut", {"proxy_type": proxy_type, "username": "nn", "password": "pw"})
            provider = DescriptorProvider(builtins["netnut"], make_connector("netnut", {"num_proxies": 1, "country_code": "US"}), credential, runtime)
            to_add, _ = await provider.sync_proxies([])
            assert re.fullmatch(rf"nn-{token}-us-sid-[1-9][0-9]{{7}}", to_add[0].username or "")

    async def test_decodo_username(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        credential = make_credential("decodo", {"username": "smith", "password": "pw"})
        connector = make_connector("decodo", {"num_proxies": 1, "country_code": "US", "session_duration_minutes": 90})
        to_add, _ = await DescriptorProvider(builtins["decodo"], connector, credential, runtime).sync_proxies([])
        assert re.fullmatch(r"user-smith-country-us-session-[a-z0-9]{12}-sessionduration-90", to_add[0].username or "")
        assert to_add[0].host == "gate.decodo.com" and to_add[0].port == 7000


class TestOxylabsCountryGroups:
    """A connector listing several countries gets num_proxies slots per country."""

    def _provider(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime, connector_config: dict[str, object]) -> DescriptorProvider:
        credential = make_credential("oxylabs", {"proxy_type": "residential", "username": "alice", "password": "pw"})
        return DescriptorProvider(builtins["oxylabs"], make_connector("oxylabs", connector_config), credential, runtime)

    async def test_slots_per_country(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        provider = self._provider(builtins, runtime, {"num_proxies": 2, "country_code": ["US", "de"]})
        assert provider.countries == ["US", "DE"]
        assert not provider.accepts_request_country()
        to_add, to_remove = await provider.sync_proxies([])
        assert to_remove == [] and len(to_add) == 4
        by_geo: dict[str, list[Proxy]] = {}
        for proxy in to_add:
            by_geo.setdefault(proxy.metadata["geo"], []).append(proxy)
        assert {k: len(v) for k, v in by_geo.items()} == {"US": 2, "DE": 2}
        for proxy in by_geo["DE"]:
            assert re.fullmatch(r"customer-alice-cc-DE-sessid-[a-z0-9]{12}", proxy.username or "")
            assert proxy.metadata["country_code"] == "DE"

    async def test_sync_keeps_groups_and_drops_removed_country(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        provider = self._provider(builtins, runtime, {"num_proxies": 1, "country_code": ["US", "DE"]})
        existing, _ = await provider.sync_proxies([])
        # Admin drops DE.
        narrowed = self._provider(builtins, runtime, {"num_proxies": 1, "country_code": ["US"]})
        to_add, to_remove = await narrowed.sync_proxies(existing)
        assert to_add == []
        assert to_remove == [p.id for p in existing if p.metadata["geo"] == "DE"]

    async def test_legacy_single_country_rows_are_adopted(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        provider = self._provider(builtins, runtime, {"num_proxies": 1, "country_code": "US"})
        legacy = Proxy(
            id="legacy", host="pr.oxylabs.io", port=7777, connector_id="conn-1", status=ProxyStatus.HEALTHY,
            username="customer-alice-cc-US-sessid-abc", password="{password}",
            metadata={"provider": "oxylabs", "proxy_type": "residential", "session_id": "abc", "country_code": "US"},
        )
        to_add, to_remove = await provider.sync_proxies([legacy])
        assert to_add == [] and to_remove == []

    async def test_all_countries_pool_provisions_on_demand(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        provider = self._provider(builtins, runtime, {"num_proxies": 2})
        assert provider.accepts_request_country()
        base, _ = await provider.sync_proxies([])
        assert len(base) == 2 and all("geo" not in p.metadata for p in base)
        fr = await provider.provision_country(base, "fr")
        assert len(fr) == 2
        assert all(p.metadata["geo"] == "FR" and "-cc-FR-" in (p.username or "") for p in fr)
        # A later sync keeps the on-demand group alive and adds nothing.
        to_add, to_remove = await provider.sync_proxies([*base, *fr])
        assert to_add == [] and to_remove == []
        # Provisioning the same country again is a no-op.
        assert await provider.provision_country([*base, *fr], "FR") == []

    async def test_port_type_lists_countries_but_never_on_demand(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        credential = make_credential("oxylabs", {"proxy_type": "isp", "username": "alice", "password": "pw"})
        provider = DescriptorProvider(builtins["oxylabs"], make_connector("oxylabs", {"num_proxies": 1}), credential, runtime)
        assert not provider.geo_targeted
        assert not provider.accepts_request_country()


class TestProxyTarget:
    def _provider(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime, proxy_type: str, connector_config: dict[str, object]) -> DescriptorProvider:
        credential = make_credential("oxylabs", {"proxy_type": proxy_type, "username": "alice", "password": "pw"})
        return DescriptorProvider(builtins["oxylabs"], make_connector("oxylabs", connector_config), credential, runtime)

    async def test_listed_countries_multiply_the_count(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        provider = self._provider(builtins, runtime, "residential", {"num_proxies": 2, "country_code": ["US", "DE"]})
        target = provider.proxy_target([])
        assert (target.total, target.per_country, target.countries, target.on_demand) == (4, 2, ["US", "DE"], [])

    async def test_all_countries_pool_counts_on_demand_groups(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        provider = self._provider(builtins, runtime, "residential", {"num_proxies": 1})
        base, _ = await provider.sync_proxies([])
        assert provider.proxy_target(base).total == 1
        es = await provider.provision_country(base, "ES")
        fr = await provider.provision_country([*base, *es], "FR")
        target = provider.proxy_target([*base, *es, *fr])
        assert target.total == 3 and target.per_country == 1
        assert target.countries == ["ES", "FR"] and target.on_demand == ["ES", "FR"]

    async def test_port_filter_counts_listed_countries(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        provider = self._provider(builtins, runtime, "isp", {"num_proxies": 3, "country_code": ["US", "DE", "FR"]})
        target = provider.proxy_target([])
        assert (target.total, target.per_country, target.countries, target.on_demand) == (9, 3, ["US", "DE", "FR"], [])

    async def test_plain_port_type_is_just_the_count(self, builtins: dict[str, ProviderDescriptor], runtime: SdkRuntime) -> None:
        target = self._provider(builtins, runtime, "isp", {"num_proxies": 5}).proxy_target([])
        assert (target.total, target.per_country, target.countries) == (5, None, [])

# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""The write tools through /mcp, as a viewer, an editor and an admin call them on both protocol paths.

Each changes what its REST counterpart changes and records the same History, as the caller through its token on the
``mcp`` channel; a viewer meets an editor's tool as one that does not exist, and nothing changes.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.testclient import TestClient

from api.core.roles import JobKind
from api.db.redis import EXIT_REPORT_STREAM_KEY, QUARANTINE_KEY
from api.jobs.messages import ExitReportMessage
from api.models.mcp import CLOUD_PAUSED, CLOUD_RESUMED
from api.models.proxy import Proxy, ProxyStatus
from api.reputation.tag_note import TagNote
from tests.conftest import api_runtime, on_app_loop, queued_job_keys
from tests.mcp.conftest import LEGACY, MODERN, Asking, McpClient, Tokens
from tests.mcp.test_read_tools import _answer, _error, _project
from tests.mcp.test_server import refused
from tests.routes.test_attention import _check, _connector, _proxies
from tests.routes.test_connectors import UDP_PORT_VENDOR_SPEC, UDP_VENDOR_SPEC
from tests.services.conftest import AWS
from tests.waits import until

# A report of a request the gateway noted under the tag job-1.
BLOCKED = {
    "username": "user_shop-cc-us-tag-job-1",
    "site": "www.google.com",
    "verdict": "bad",
    "reason": "captcha",
}


@pytest.fixture(autouse=True)
def _empty_tables(db_session: AsyncSession) -> None:
    """Every test starts on empty tables, before its app does, so the History an answer reads is its own."""


def _history(
    client: TestClient, admin: dict[str, str], entity: str, entity_id: str, action: str
) -> list[dict[str, Any]]:
    """The entity's History entries of ``action``, the newest first."""
    response = client.get(f"/api/v1/audit/{entity}/{entity_id}", headers=admin)
    assert response.status_code == 200, response.text
    return [entry for entry in response.json()["entries"] if entry["action"] == action]


def _through_assistant(entry: dict[str, Any], role: str) -> None:
    """The entry is the role's service account's, through its MCP-only token, on the mcp channel."""
    assert entry["actor"].startswith(f"assistant-{role}-")
    details = entry["details"]
    assert (details["auth_token"], details["channel"]) == (f"{role} assistant", "mcp")
    assert details["auth_token_id"]


def _queued(client: TestClient, kind: JobKind) -> list[str]:
    return on_app_loop(client, queued_job_keys, api_runtime(client).redis_client, kind)


def _quarantine(client: TestClient, ends: dict[str, float]) -> None:
    on_app_loop(client, api_runtime(client).redis_client.client.zadd, QUARANTINE_KEY, ends)


def _quarantined(client: TestClient) -> list[str]:
    return sorted(
        on_app_loop(client, api_runtime(client).redis_client.client.zrange, QUARANTINE_KEY, 0, -1)
    )


class TestReportExits:
    @pytest.fixture
    def recording(self, async_client: TestClient, auth_headers: dict[str, str]) -> dict[str, Any]:
        """A project whose exit reputation records, held by the api's project map, and a gateway's note of job-1."""
        project = _project(async_client, auth_headers, "shop", exit_reputation="record")
        projects = api_runtime(async_client).project_map

        def mapped() -> bool:
            held = projects.get(project["id"])
            return held is not None and held.exit_reputation.records

        on_app_loop(async_client, until, mapped)
        note = TagNote(connector_id="pool", proxy_id="row-1", ip="203.0.113.7").model_dump_json()
        redis = api_runtime(async_client).redis_client.client
        on_app_loop(async_client, redis.set, TagNote.key(project["id"], "job-1"), note)
        return project

    def test_any_role_reports_as_rest_takes_them(
        self, asking: Asking, recording: dict[str, Any]
    ) -> None:
        taken = _answer(
            asking.mcp, "octoprox_report_exits", {"project": "SHOP", "reports": [BLOCKED]}
        )

        assert (taken["accepted"], taken["rejected"]) == (1, 0)
        [result] = taken["results"]
        assert (result["status"], result["ip"], result["connector_id"]) == (
            "accepted",
            "203.0.113.7",
            "pool",
        )
        client = asking.mcp.http
        entries = on_app_loop(
            client, api_runtime(client).redis_client.client.xrange, EXIT_REPORT_STREAM_KEY
        )
        [message] = [
            ExitReportMessage.model_validate_json(fields["item"]) for _id, fields in entries
        ]
        assert (message.project_id, message.reason) == (recording["id"], "captcha")
        # The workers learn who reported, through which token.
        assert message.reporter_id is not None and message.token_id is not None

    def test_the_api_reads_no_postgres_beyond_the_caller_s_token(
        self, async_client: TestClient, tokens: Tokens, recording: dict[str, Any]
    ) -> None:
        mcp = McpClient(async_client, tokens.viewer, MODERN)
        engine = async_client.app.state.node.engine  # type: ignore[attr-defined]
        statements: list[str] = []

        def record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
            statements.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", record)
        try:
            taken = _answer(mcp, "octoprox_report_exits", {"project": "shop", "reports": [BLOCKED]})
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", record)

        assert taken["accepted"] == 1
        # The caller's token is read as on every request, and nothing else is.
        assert any("FROM api_tokens" in statement for statement in statements)
        assert [statement for statement in statements if "api_tokens" not in statement] == []

    def test_a_project_whose_reputation_is_off_is_refused_as_on_rest(
        self, async_client: TestClient, auth_headers: dict[str, str], tokens: Tokens
    ) -> None:
        project = _project(async_client, auth_headers, "quiet")
        projects = api_runtime(async_client).project_map
        on_app_loop(async_client, until, lambda: projects.get(project["id"]) is not None)

        text = _error(
            McpClient(async_client, tokens.viewer),
            "octoprox_report_exits",
            {"project": "quiet", "reports": [BLOCKED]},
        )

        assert (
            text
            == "Error executing tool octoprox_report_exits: Exit reputation is off for this project"
        )

    def test_at_most_a_hundred_reports_a_call(
        self, async_client: TestClient, tokens: Tokens, recording: dict[str, Any]
    ) -> None:
        text = _error(
            McpClient(async_client, tokens.viewer),
            "octoprox_report_exits",
            {"project": "shop", "reports": [BLOCKED] * 101},
        )

        assert "at most 100 items" in text
        assert (
            on_app_loop(
                async_client,
                api_runtime(async_client).redis_client.client.xlen,
                EXIT_REPORT_STREAM_KEY,
            )
            == 0
        )

    def test_an_unknown_project_names_the_known_ones_from_the_project_map(
        self, async_client: TestClient, tokens: Tokens, recording: dict[str, Any]
    ) -> None:
        arguments = {"project": "shoes", "reports": [BLOCKED]}

        text = _error(
            McpClient(async_client, tokens.viewer, MODERN), "octoprox_report_exits", arguments
        )

        assert (
            text
            == "Error executing tool octoprox_report_exits: No project is named 'shoes'. Known: shop"
        )


class TestMuteAndUnmute:
    @pytest.fixture
    def failing(self, async_client: TestClient, auth_headers: dict[str, str]) -> dict[str, Any]:
        """A project whose one connector's proxies all fail their checks: one problem line, pool_no_routable."""
        project = _project(async_client, auth_headers, "shop")
        _proxies(
            async_client,
            _connector(async_client, project["id"], "Static"),
            3,
            ProxyStatus.UNHEALTHY,
        )
        _check(async_client)
        return project

    def test_an_editor_mutes_and_unmutes_with_history_naming_the_assistant(
        self, asking: Asking, auth_headers: dict[str, str], failing: dict[str, Any]
    ) -> None:
        role, mcp = asking
        client = mcp.http
        if role == "viewer":
            refused(mcp, "octoprox_mute", {"project": "shop", "key": "pool_no_routable"})
            refused(mcp, "octoprox_unmute", {"project": "shop", "key": "pool_no_routable"})
            assert (
                client.get(
                    f"/api/v1/projects/{failing['id']}/attention", headers=auth_headers
                ).json()["muted"]
                == 0
            )
            return

        muted = _answer(
            mcp, "octoprox_mute", {"project": "shop", "key": "pool_no_routable", "duration": "week"}
        )
        unmuted = _answer(mcp, "octoprox_unmute", {"project": "shop", "key": "pool_no_routable"})
        again = _answer(mcp, "octoprox_unmute", {"project": "shop", "key": "pool_no_routable"})

        [line] = muted["lines"]
        assert (
            muted["problems"],
            muted["muted"],
            line["mute"]["duration"],
            line["mute"]["active"],
        ) == (0, 1, "week", True)
        assert line["mute"]["muted_by"].startswith(f"assistant-{role}-")
        assert (
            unmuted["removed"],
            unmuted["attention"]["problems"],
            unmuted["attention"]["lines"][0]["mute"],
        ) == (True, 1, None)
        # Nothing was muted the second time: nothing changes and History records nothing.
        assert (again["removed"], again["attention"]["muted"]) == (False, 0)
        [mute] = _history(client, auth_headers, "project", failing["id"], "muted")
        [unmute] = _history(client, auth_headers, "project", failing["id"], "unmuted")
        for entry in (mute, unmute):
            _through_assistant(entry, role)
        assert mute["details"]["line"] == unmute["details"]["line"]

    def test_a_line_that_needs_no_attention_is_the_rest_refusal(
        self, async_client: TestClient, tokens: Tokens, failing: dict[str, Any]
    ) -> None:
        text = _error(
            McpClient(async_client, tokens.editor),
            "octoprox_mute",
            {"project": "shop", "key": "connectors_off"},
        )

        assert (
            text == "Error executing tool octoprox_mute: Nothing with that key needs attention now"
        )

    def test_the_entry_is_of_the_request_the_assistant_sent(
        self,
        async_client: TestClient,
        auth_headers: dict[str, str],
        tokens: Tokens,
        failing: dict[str, Any],
    ) -> None:
        mcp = McpClient(async_client, tokens.editor, MODERN)
        call = {
            "name": "octoprox_mute",
            "arguments": {"project": "shop", "key": "pool_no_routable"},
        }

        response = mcp.post("tools/call", call, name="octoprox_mute")

        assert response.status_code == 200 and response.json()["result"]["isError"] is False
        [entry] = _history(async_client, auth_headers, "project", failing["id"], "muted")
        assert entry["request_id"] == response.headers["x-request-id"]


class TestUnquarantine:
    @pytest.fixture
    def held(
        self, async_client: TestClient, auth_headers: dict[str, str]
    ) -> tuple[dict[str, Any], list[Proxy]]:
        """Three proxies of the project's ISP connector in quarantine, the third with the least left, and a fourth
        that is not."""
        project = _project(async_client, auth_headers, "shop")
        proxies = _proxies(async_client, _connector(async_client, project["id"], "ISP"), 4)
        now = time.time()
        _quarantine(
            async_client,
            {proxies[0].id: now + 600, proxies[1].id: now + 300, proxies[2].id: now + 60},
        )
        return project, proxies

    def test_an_editor_lifts_the_proxies_named_with_history_naming_the_assistant(
        self, asking: Asking, auth_headers: dict[str, str], held: tuple[dict[str, Any], list[Proxy]]
    ) -> None:
        role, mcp = asking
        project, proxies = held
        asked = {"project": "shop", "proxy_ids": [proxies[0].id, proxies[3].id, "nope"]}
        if role == "viewer":
            refused(mcp, "octoprox_unquarantine", asked)
            assert _quarantined(mcp.http) == sorted(proxy.id for proxy in proxies[:3])
            return

        lift = _answer(mcp, "octoprox_unquarantine", asked)

        assert lift == {
            "lifted": [proxies[0].id],
            "not_quarantined": [proxies[3].id],
            "not_found": ["nope"],
            "remaining": 0,
        }
        assert _quarantined(mcp.http) == sorted([proxies[1].id, proxies[2].id])
        [entry] = _history(mcp.http, auth_headers, "proxy", proxies[0].id, "unquarantined")
        _through_assistant(entry, role)
        assert entry["project_id"] == project["id"]

    @pytest.mark.parametrize("path", [LEGACY, MODERN])
    def test_a_connector_s_longest_left_go_first(
        self,
        async_client: TestClient,
        tokens: Tokens,
        held: tuple[dict[str, Any], list[Proxy]],
        path: str,
    ) -> None:
        _project_, proxies = held

        lift = _answer(
            McpClient(async_client, tokens.editor, path),
            "octoprox_unquarantine",
            {"project": "shop", "connector": "isp"},
        )

        assert lift == {
            "lifted": [proxies[0].id, proxies[1].id, proxies[2].id],
            "not_quarantined": [],
            "not_found": [],
            "remaining": 0,
        }
        assert _quarantined(async_client) == []

    @pytest.mark.parametrize("arguments", [{}, {"proxy_ids": ["p1"], "connector": "ISP"}])
    def test_the_proxies_or_their_connector_one_of_the_two(
        self,
        async_client: TestClient,
        tokens: Tokens,
        held: tuple[dict[str, Any], list[Proxy]],
        arguments: dict[str, Any],
    ) -> None:
        text = _error(
            McpClient(async_client, tokens.editor),
            "octoprox_unquarantine",
            {"project": "shop", **arguments},
        )

        assert (
            text
            == "Error executing tool octoprox_unquarantine: Give proxy_ids or a connector, one of the two"
        )
        assert len(_quarantined(async_client)) == 3


class TestSetConnector:
    @pytest.fixture
    def pools(self, async_client: TestClient, auth_headers: dict[str, str]) -> dict[str, Any]:
        """Two static connectors of one healthy proxy each at the default weight, and an AWS connector."""
        project = _project(async_client, auth_headers, "shop")
        for name in ("Main", "Spare"):
            _proxies(async_client, _connector(async_client, project["id"], name), 1)
        _connector(async_client, project["id"], "AWS", "aws", config=AWS.connector)
        return project

    def test_an_editor_weighs_a_connector_with_history_naming_the_assistant(
        self, asking: Asking, auth_headers: dict[str, str], pools: dict[str, Any]
    ) -> None:
        role, mcp = asking
        client = mcp.http
        connectors = client.get(
            f"/api/v1/projects/{pools['id']}/connectors", headers=auth_headers
        ).json()["connectors"]
        main = next(connector for connector in connectors if connector["name"] == "Main")
        if role == "viewer":
            refused(
                mcp,
                "octoprox_set_connector",
                {"project": "shop", "connector": "main", "enabled": False},
            )
            stored = client.get(
                f"/api/v1/projects/{pools['id']}/connectors/{main['id']}", headers=auth_headers
            ).json()
            assert (stored["enabled"], stored["routing_config"]) == (True, {})
            return

        change = _answer(
            mcp, "octoprox_set_connector", {"project": "shop", "connector": "main", "weight": 3}
        )

        assert (change["changed"], change["connector_id"], change["name"], change["cloud"]) == (
            True,
            main["id"],
            "Main",
            False,
        )
        assert (
            change["before"]["weight"],
            change["after"]["weight"],
            change["after"]["enabled"],
            change["instances"],
        ) == (1, 3, True, None)
        # Read after the change: three parts of four against the spare.
        assert (change["share"]["weight"], change["share"]["expected_share"]) == (3, 75.0)
        [entry] = _history(client, auth_headers, "connector", main["id"], "updated")
        _through_assistant(entry, role)
        assert entry["changes"] == {"routing_config.weight": [None, 3]}

    def test_pausing_a_cloud_connector_asks_for_the_runs_an_edit_does_and_says_its_instances_go(
        self,
        async_client: TestClient,
        auth_headers: dict[str, str],
        tokens: Tokens,
        pools: dict[str, Any],
    ) -> None:
        mcp = McpClient(async_client, tokens.editor, MODERN)
        on_app_loop(async_client, api_runtime(async_client).redis_client.client.flushdb)

        paused = _answer(
            mcp, "octoprox_set_connector", {"project": "shop", "connector": "aws", "enabled": False}
        )
        by_tool = (_queued(async_client, JobKind.SCALE), _queued(async_client, JobKind.ALERTS))
        resumed = _answer(
            mcp, "octoprox_set_connector", {"project": "shop", "connector": "aws", "enabled": True}
        )
        on_app_loop(async_client, api_runtime(async_client).redis_client.client.flushdb)
        url = f"/api/v1/projects/{pools['id']}/connectors/{paused['connector_id']}"
        assert (
            async_client.patch(url, json={"enabled": False}, headers=auth_headers).status_code
            == 200
        )

        assert (
            paused["changed"],
            paused["cloud"],
            paused["after"]["enabled"],
            paused["instances"],
        ) == (True, True, False, CLOUD_PAUSED)
        assert (resumed["after"]["enabled"], resumed["instances"]) == (True, CLOUD_RESUMED)
        # The scale run drains and terminates the instances, as after the edit in the UI.
        assert by_tool == (
            _queued(async_client, JobKind.SCALE),
            _queued(async_client, JobKind.ALERTS),
        )
        assert by_tool == ([paused["connector_id"]], [pools["id"]])

    def test_nothing_to_change_writes_and_asks_for_nothing(
        self,
        async_client: TestClient,
        auth_headers: dict[str, str],
        tokens: Tokens,
        pools: dict[str, Any],
    ) -> None:
        on_app_loop(async_client, api_runtime(async_client).redis_client.client.flushdb)

        change = _answer(
            McpClient(async_client, tokens.editor),
            "octoprox_set_connector",
            {
                "project": "shop",
                "connector": "AWS",
                "enabled": True,
                "weight": 1,
                "max_proxies": 4,
                "countries": [],
                "rate_limit": "off",
                "health_check_interval": "default",
                "traffic": {"action": "alert"},
            },
        )

        assert (change["changed"], change["instances"]) == (False, None)
        assert change["before"] == change["after"]
        assert (
            _history(async_client, auth_headers, "connector", change["connector_id"], "updated")
            == []
        )
        assert (_queued(async_client, JobKind.SCALE), _queued(async_client, JobKind.ALERTS)) == (
            [],
            [],
        )

    def test_maximum_proxies_and_countries_go_where_its_type_keeps_them(
        self,
        async_client: TestClient,
        auth_headers: dict[str, str],
        tokens: Tokens,
        pools: dict[str, Any],
    ) -> None:
        on_app_loop(async_client, api_runtime(async_client).redis_client.client.flushdb)

        change = _answer(
            McpClient(async_client, tokens.editor),
            "octoprox_set_connector",
            {"project": "shop", "connector": "aws", "max_proxies": 6, "countries": ["us", "gb"]},
        )

        before, after = change["before"], change["after"]
        assert (before["max_proxies"], before["countries"]) == (4, [])
        assert (after["max_proxies"], after["countries"], change["changed"]) == (6, ["US", "GB"], True)
        url = f"/api/v1/projects/{pools['id']}/connectors/{change['connector_id']}"
        stored = async_client.get(url, headers=auth_headers).json()["config"]
        assert (stored["max_proxies"], stored["countries"], stored["min_proxies"]) == (6, ["US", "GB"], 1)
        # The scale run an edit asks for.
        assert _queued(async_client, JobKind.SCALE) == [change["connector_id"]]
        [entry] = _history(async_client, auth_headers, "connector", change["connector_id"], "updated")
        assert {"config.max_proxies", "config.countries"} <= entry["changes"].keys()

    def test_a_static_connector_has_no_maximum_proxies(
        self, async_client: TestClient, tokens: Tokens, pools: dict[str, Any]
    ) -> None:
        text = _error(
            McpClient(async_client, tokens.editor),
            "octoprox_set_connector",
            {"project": "shop", "connector": "main", "max_proxies": 5},
        )

        assert text == "Error executing tool octoprox_set_connector: Main has no Maximum proxies to set"

    def test_a_rate_limit_is_set_merged_and_turned_off_letting_its_quarantined_proxies_out(
        self,
        async_client: TestClient,
        auth_headers: dict[str, str],
        tokens: Tokens,
        pools: dict[str, Any],
    ) -> None:
        mcp = McpClient(async_client, tokens.editor)
        main = {"project": "shop", "connector": "main"}
        limit = {
            "max_requests": 10,
            "window_seconds": 3600,
            "quarantine_seconds_min": 60,
            "quarantine_seconds_max": 120,
        }
        partial = _error(mcp, "octoprox_set_connector", {**main, "rate_limit": {"max_requests": 10}})
        proxies = async_client.get(
            f"/api/v1/projects/{pools['id']}/proxies", headers=auth_headers
        ).json()["proxies"]
        [held] = [proxy["id"] for proxy in proxies if proxy["connector_name"] == "Main"]
        _quarantine(async_client, {held: time.time() + 600})

        added = _answer(mcp, "octoprox_set_connector", {**main, "rate_limit": limit})
        merged = _answer(mcp, "octoprox_set_connector", {**main, "rate_limit": {"max_requests": 20}})
        removed = _answer(mcp, "octoprox_set_connector", {**main, "rate_limit": "off"})

        assert partial == (
            "Error executing tool octoprox_set_connector: Main has no rate limit yet; give window_seconds, "
            "quarantine_seconds_min, quarantine_seconds_max too"
        )
        assert (added["before"]["rate_limit"], added["after"]["rate_limit"]) == (
            None,
            {**limit, "sticky_quarantine": False},
        )
        assert merged["after"]["rate_limit"] == {
            **limit,
            "max_requests": 20,
            "sticky_quarantine": False,
        }
        assert (removed["changed"], removed["after"]["rate_limit"]) == (True, None)
        # A new rate limit lets the proxies quarantined under the old one out, as an edit does.
        assert _quarantined(async_client) == []

    def test_the_health_check_interval_and_back_to_the_install_s(
        self, async_client: TestClient, tokens: Tokens, pools: dict[str, Any]
    ) -> None:
        mcp = McpClient(async_client, tokens.editor)
        main = {"project": "shop", "connector": "main"}

        own = _answer(mcp, "octoprox_set_connector", {**main, "health_check_interval": 300})
        default = _answer(mcp, "octoprox_set_connector", {**main, "health_check_interval": "default"})

        assert (own["before"]["health_check_interval_seconds"], own["after"]["health_check_interval_seconds"]) == (
            None,
            300,
        )
        assert default["after"]["health_check_interval_seconds"] is None

    def test_traffic_settings_merge_with_the_limit_in_gb(
        self,
        async_client: TestClient,
        auth_headers: dict[str, str],
        tokens: Tokens,
        pools: dict[str, Any],
    ) -> None:
        mcp = McpClient(async_client, tokens.editor)
        main = {"project": "shop", "connector": "main"}

        limited = _answer(
            mcp, "octoprox_set_connector", {**main, "traffic": {"limit_gb": 5, "action": "block"}}
        )
        priced = _answer(
            mcp,
            "octoprox_set_connector",
            {**main, "traffic": {"limit_gb": None, "price_per_gb": 1.5, "period": None}},
        )

        assert (limited["after"]["traffic"]["limit_bytes"], limited["after"]["traffic"]["action"]) == (
            5_000_000_000,
            "block",
        )
        traffic = priced["after"]["traffic"]
        # A null limit or price removes it; a null elsewhere leaves the setting as it is.
        assert (traffic["limit_bytes"], traffic["price_per_gb"], traffic["action"], traffic["period"]) == (
            None,
            1.5,
            "block",
            "month",
        )
        url = f"/api/v1/projects/{pools['id']}/connectors/{priced['connector_id']}"
        assert async_client.get(url, headers=auth_headers).json()["traffic_config"] == {
            "action": "block",
            "price_per_gb": 1.5,
        }

    def test_http3_on_where_the_provider_declares_a_relay_shown_by_the_connectors_tool_and_off_again(
        self,
        async_client: TestClient,
        auth_headers: dict[str, str],
        tokens: Tokens,
        pools: dict[str, Any],
    ) -> None:
        added_vendor = async_client.post("/api/v1/providers", json={"spec": UDP_VENDOR_SPEC}, headers=auth_headers)
        assert added_vendor.status_code == 201, added_vendor.text
        resi = _connector(
            async_client,
            pools["id"],
            "Resi",
            "udpvendor",
            credential={"proxy_type": "res", "username": "u", "password": "p"},
            config={"num_proxies": 1},
        )
        mcp = McpClient(async_client, tokens.editor)
        named = {"project": "shop", "connector": "resi"}

        added = _answer(mcp, "octoprox_set_connector", {**named, "udp_enabled": True})
        shown = _answer(McpClient(async_client, tokens.viewer), "octoprox_connectors", named)
        off = _answer(mcp, "octoprox_set_connector", {**named, "udp_enabled": False})
        static = _error(mcp, "octoprox_set_connector", {"project": "shop", "connector": "main", "udp_enabled": True})

        # The relay the provider's YAML declares shows while HTTP/3 is on.
        relay = {"port": 1080, "username_suffix": "-udp"}
        assert (added["changed"], added["before"]["udp_enabled"], added["before"]["udp"]) == (True, False, None)
        assert (added["after"]["udp_enabled"], added["after"]["udp"]) == (True, relay)
        assert shown["connectors"][0]["udp_enabled"] is True
        assert (off["changed"], off["after"]["udp_enabled"], off["after"]["udp"]) == (True, False, None)
        assert static == (
            "Error executing tool octoprox_set_connector: Main cannot take HTTP/3 (UDP): it is a static connector. "
            "Only vendor connectors with sessions whose provider YAML declares a UDP relay (udp) can."
        )
        first, _off = reversed(_history(async_client, auth_headers, "connector", resi.id, "updated"))
        assert first["changes"] == {"udp_enabled": [False, True]}

    def test_http3_shows_the_port_rendered_for_the_connector(
        self,
        async_client: TestClient,
        auth_headers: dict[str, str],
        tokens: Tokens,
        pools: dict[str, Any],
    ) -> None:
        """The YAML gives the port as a connector field: the answer names the port this connector uses."""
        added_vendor = async_client.post("/api/v1/providers", json={"spec": UDP_PORT_VENDOR_SPEC}, headers=auth_headers)
        assert added_vendor.status_code == 201, added_vendor.text
        credential = {"proxy_type": "res", "username": "u", "password": "p"}
        _connector(async_client, pools["id"], "Own", "udpportvendor", credential=credential, config={"udp_port": 10800})
        _connector(async_client, pools["id"], "Default", "udpportvendor", credential=credential, config={})
        mcp = McpClient(async_client, tokens.editor)

        turn_on = {"project": "shop", "udp_enabled": True}
        own = _answer(mcp, "octoprox_set_connector", {**turn_on, "connector": "own"})
        default = _answer(mcp, "octoprox_set_connector", {**turn_on, "connector": "default"})

        assert (own["before"]["udp"], own["after"]["udp"]) == (None, {"port": 10800, "username_suffix": None})
        assert default["after"]["udp"] == {"port": 1080, "username_suffix": None}

    def test_a_setting_must_be_given(
        self, async_client: TestClient, tokens: Tokens, pools: dict[str, Any]
    ) -> None:
        text = _error(
            McpClient(async_client, tokens.editor),
            "octoprox_set_connector",
            {"project": "shop", "connector": "main"},
        )

        assert text == "Error executing tool octoprox_set_connector: Give at least one setting to change"

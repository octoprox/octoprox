# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for project endpoints, on an api process: writes through the project service, reads from Postgres and Redis.

The app runs no worker, so a write that starts work is checked by the job
it asks for (its key on the job's stream), not by the job's effect.
"""

import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from api.core.config import Settings
from api.core.roles import JobKind
from api.core.username_params import LOCATION_INVALID_COUNTRY, LOCATION_NEEDS_COUNTRY
from api.db.redis import QUARANTINE_KEY
from api.models.proxy import Proxy, ProxyProtocol, ProxyStatus
from tests.conftest import api_runtime, on_app_loop, queued_jobs
from tests.routes.test_connectors import UDP_VENDOR_SPEC


class TestProjectEndpoints:
    """Tests for project CRUD endpoints."""

    def test_list_projects_default(self, authenticated_client: TestClient) -> None:
        """Test listing projects returns successfully."""
        response = authenticated_client.get("/api/v1/projects")

        assert response.status_code == 200
        data = response.json()
        # Verify response structure (may be empty if other tests truncated tables)
        assert "total" in data
        assert "projects" in data
        assert isinstance(data["projects"], list)
        assert data["total"] >= 0

    def test_create_project(
        self,
        authenticated_client: TestClient,
        sample_project_data: dict[str, Any],
    ) -> None:
        """Test creating a new project."""
        response = authenticated_client.post("/api/v1/projects", json=sample_project_data)

        assert response.status_code == 201
        data = response.json()
        assert data["name"] == sample_project_data["name"]
        assert data["username"] == sample_project_data["username"]
        assert "id" in data
        assert "created_at" in data

    def test_create_project_duplicate_username(
        self,
        authenticated_client: TestClient,
        sample_project_data: dict[str, Any],
    ) -> None:
        """Test creating a project with duplicate username fails."""
        # Create first project
        authenticated_client.post("/api/v1/projects", json=sample_project_data)

        # Try to create another with same username
        response = authenticated_client.post(
            "/api/v1/projects", json={**sample_project_data, "name": f"{sample_project_data['name']} B"}
        )

        assert response.status_code == 400
        assert response.json()["detail"] == f"Project with username '{sample_project_data['username']}' already exists"

    def test_create_project_duplicate_name(
        self,
        authenticated_client: TestClient,
        sample_project_data: dict[str, Any],
    ) -> None:
        """A name another project holds is refused by the unique index as a 400 (it was a 500)."""
        assert authenticated_client.post("/api/v1/projects", json=sample_project_data).status_code == 201

        response = authenticated_client.post(
            "/api/v1/projects", json={**sample_project_data, "username": f"{sample_project_data['username']}_b"}
        )

        assert response.status_code == 400
        assert response.json()["detail"] == f"Project with name '{sample_project_data['name']}' already exists"

    def test_create_project_unknown_strategy(
        self,
        authenticated_client: TestClient,
        sample_project_data: dict[str, Any],
    ) -> None:
        response = authenticated_client.post(
            "/api/v1/projects", json={**sample_project_data, "routing_strategy": "fastest_first"}
        )

        assert response.status_code == 400
        assert "fastest_first" in response.json()["detail"]

    def test_get_project(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
    ) -> None:
        """Test getting a specific project."""
        project_id = created_project["id"]
        response = authenticated_client.get(f"/api/v1/projects/{project_id}")

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == project_id
        assert data["name"] == created_project["name"]

    def test_get_project_not_found(self, authenticated_client: TestClient) -> None:
        """Test getting a non-existent project."""
        response = authenticated_client.get("/api/v1/projects/non-existent-id")

        assert response.status_code == 404

    def test_counts_come_from_postgres(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
        created_connector: dict[str, Any],
    ) -> None:
        """A project's counts are what it holds; its proxy counts are its pool's."""
        project_id = created_project["id"]

        data = authenticated_client.get(f"/api/v1/projects/{project_id}").json()
        assert (data["credential_count"], data["connector_count"], data["proxy_count"]) == (1, 1, 0)
        listed = next(p for p in authenticated_client.get("/api/v1/projects").json()["projects"] if p["id"] == project_id)
        assert (listed["credential_count"], listed["connector_count"], listed["healthy_proxy_count"]) == (1, 1, 0)

        _add_proxy(authenticated_client, created_connector["id"], ProxyStatus.HEALTHY)
        _add_proxy(authenticated_client, created_connector["id"], ProxyStatus.UNHEALTHY)
        data = authenticated_client.get(f"/api/v1/projects/{project_id}").json()
        assert (data["proxy_count"], data["healthy_proxy_count"]) == (2, 1)

    def test_update_project(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
    ) -> None:
        """Test updating a project."""
        project_id = created_project["id"]
        update_data = {"name": "Updated Name", "description": "Updated description"}

        response = authenticated_client.patch(f"/api/v1/projects/{project_id}", json=update_data)

        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "Updated Name"
        assert data["description"] == "Updated description"

    def test_update_project_not_found(self, authenticated_client: TestClient) -> None:
        """Test updating a non-existent project."""
        response = authenticated_client.patch(
            "/api/v1/projects/non-existent-id",
            json={"name": "New Name"},
        )

        assert response.status_code == 404

    def test_the_observation_log_settings_round_trip_and_an_empty_string_inherits_again(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
    ) -> None:
        url = f"/api/v1/projects/{created_project['id']}"
        assert (created_project["observation_log"], created_project["observation_retention_days"]) == (True, None)

        edited = authenticated_client.patch(url, json={"observation_log": False, "observation_retention_days": 0})
        assert edited.status_code == 200
        assert (edited.json()["observation_log"], edited.json()["observation_retention_days"]) == (False, 0)
        # The list carries them too: the project page edits from it.
        listed = {p["id"]: p for p in authenticated_client.get("/api/v1/projects").json()["projects"]}
        assert listed[created_project["id"]]["observation_retention_days"] == 0

        cleared = authenticated_client.patch(url, json={"observation_retention_days": ""})
        assert cleared.status_code == 200 and cleared.json()["observation_retention_days"] is None
        assert cleared.json()["observation_log"] is False
        assert authenticated_client.patch(url, json={"observation_retention_days": -1}).status_code == 422
        # The hourly retention counts back from now, so a day count past ten years is refused.
        assert authenticated_client.patch(url, json={"observation_retention_days": 3651}).status_code == 422
        assert authenticated_client.patch(url, json={"observation_retention_days": 3650}).status_code == 200

    def test_exit_reputation_is_off_with_its_defaults_until_set_and_its_settings_round_trip(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
    ) -> None:
        url = f"/api/v1/projects/{created_project['id']}"
        fields = (
            "exit_reputation",
            "exit_reputation_avoid_minutes",
            "exit_reputation_half_life_hours",
            "exit_reputation_connector_half_life_requests",
            "exit_reputation_connector_half_life_minutes",
            "exit_reputation_bad_reports",
            "exit_reputation_bad_share",
            "exit_reputation_strength",
            "exit_reputation_floor",
            "exit_reputation_retention_days",
        )
        assert tuple(created_project[field] for field in fields) == ("off", 60, 24, 100, 10, 1, 50, 1, 10, 30)

        edited = authenticated_client.patch(
            url,
            json={
                "exit_reputation": "record",
                "exit_reputation_avoid_minutes": 30,
                "exit_reputation_half_life_hours": 12,
                "exit_reputation_connector_half_life_requests": 500,
                "exit_reputation_connector_half_life_minutes": 45,
                "exit_reputation_bad_reports": 3,
                "exit_reputation_bad_share": 25,
                "exit_reputation_strength": 10,
                "exit_reputation_floor": 5,
                "exit_reputation_retention_days": 90,
            },
        )
        assert edited.status_code == 200
        assert tuple(edited.json()[field] for field in fields) == ("record", 30, 12, 500, 45, 3, 25, 10, 5, 90)
        # An edit that leaves them out keeps them, and the list carries them: the project page edits from it.
        kept = authenticated_client.patch(url, json={"description": "kept", "exit_reputation": "avoid"})
        assert tuple(kept.json()[field] for field in fields) == ("avoid", 30, 12, 500, 45, 3, 25, 10, 5, 90)
        listed = {p["id"]: p for p in authenticated_client.get("/api/v1/projects").json()["projects"]}
        assert tuple(listed[created_project["id"]][field] for field in fields) == (
            "avoid", 30, 12, 500, 45, 3, 25, 10, 5, 90
        )
        assert tuple(authenticated_client.get(url).json()[field] for field in fields) == (
            "avoid", 30, 12, 500, 45, 3, 25, 10, 5, 90
        )

    @pytest.mark.parametrize(
        ("field", "refused", "taken"),
        [
            ("exit_reputation_avoid_minutes", (0, 10_081), (1, 10_080)),
            ("exit_reputation_half_life_hours", (0, 169), (1, 168)),
            # Below 20 a busy connector's weighted requests would never reach the 20 a factor needs.
            ("exit_reputation_connector_half_life_requests", (19, 10_001), (20, 10_000)),
            # Minutes up to a day; "Remember for" caps the memory as well.
            ("exit_reputation_connector_half_life_minutes", (0, 1441), (1, 1440)),
            ("exit_reputation_bad_reports", (0, 11), (1, 10)),
            ("exit_reputation_bad_share", (0, 100), (1, 99)),
            ("exit_reputation_strength", (0, 21), (1, 20)),
            # In percent: 100 never lowers a dynamic connector's weight.
            ("exit_reputation_floor", (0, 101), (1, 100)),
            # Days after the data was last used; 0 keeps it forever.
            ("exit_reputation_retention_days", (-1, 366), (0, 365)),
            # Prefer was dropped: the modes are off, record and avoid.
            ("exit_reputation", ("prefer", ""), ("off", "avoid")),
        ],
    )
    def test_exit_reputation_settings_are_bounded(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
        field: str,
        refused: tuple[Any, Any],
        taken: tuple[Any, Any],
    ) -> None:
        """A half-life past a week changes nothing (an avoid never lasts longer), so it is refused rather than kept."""
        url = f"/api/v1/projects/{created_project['id']}"
        for value in refused:
            assert authenticated_client.patch(url, json={field: value}).status_code == 422
        for value in taken:
            answer = authenticated_client.patch(url, json={field: value})
            assert answer.status_code == 200 and answer.json()[field] == value

    def test_a_project_is_created_with_its_exit_reputation(
        self,
        authenticated_client: TestClient,
        sample_project_data: dict[str, Any],
    ) -> None:
        created = authenticated_client.post(
            "/api/v1/projects",
            json={
                **sample_project_data,
                "exit_reputation": "record",
                "exit_reputation_half_life_hours": 48,
                "exit_reputation_connector_half_life_requests": 250,
                "exit_reputation_connector_half_life_minutes": 60,
                "exit_reputation_strength": 5,
                "exit_reputation_floor": 20,
                "exit_reputation_retention_days": 0,
            },
        )
        assert created.status_code == 201
        body = created.json()
        assert (
            body["exit_reputation"],
            body["exit_reputation_half_life_hours"],
            body["exit_reputation_connector_half_life_requests"],
            body["exit_reputation_connector_half_life_minutes"],
            body["exit_reputation_strength"],
            body["exit_reputation_floor"],
            body["exit_reputation_retention_days"],
        ) == ("record", 48, 250, 60, 5, 20, 0)

        for refused_field in (
            {"exit_reputation_bad_share": 0},
            {"exit_reputation_connector_half_life_requests": 10},
            {"exit_reputation_connector_half_life_minutes": 0},
            {"exit_reputation_strength": 21},
            {"exit_reputation_floor": 0},
            {"exit_reputation_retention_days": 366},
        ):
            refused = authenticated_client.post(
                "/api/v1/projects",
                json={**sample_project_data, "name": "other", "username": "other-user", **refused_field},
            )
            assert refused.status_code == 422

    def test_a_save_from_the_project_list_keeps_the_metrics_retention(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
    ) -> None:
        """The project page edits from the list and sends back every field its form holds."""
        url = f"/api/v1/projects/{created_project['id']}"
        assert authenticated_client.patch(url, json={"metrics_retention_days": 30}).status_code == 200

        listed = {p["id"]: p for p in authenticated_client.get("/api/v1/projects").json()["projects"]}
        form = {
            field: listed[created_project["id"]][field]
            for field in ("name", "description", "username", "password", "routing_strategy", "metrics_retention_days")
        }
        saved = authenticated_client.patch(url, json={**form, "description": "edited"})

        assert saved.status_code == 200
        assert saved.json()["metrics_retention_days"] == 30

    def test_delete_project(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
    ) -> None:
        """Test deleting a project."""
        project_id = created_project["id"]

        response = authenticated_client.request(
            "DELETE",
            f"/api/v1/projects/{project_id}",
            json={"confirmation": "permanently delete"},
        )

        assert response.status_code == 204

        # Verify it's deleted
        get_response = authenticated_client.get(f"/api/v1/projects/{project_id}")
        assert get_response.status_code == 404

    def test_a_project_with_a_cloud_connector_is_accepted_for_deletion_and_listed_until_it_goes(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
    ) -> None:
        """202: the scale job terminates the instances first; meanwhile the project shows as deleting and takes no connector."""
        url = f"/api/v1/projects/{created_project['id']}"
        credential = authenticated_client.post(
            f"{url}/credentials",
            json={"name": "aws", "type": "aws", "config": {"access_key": "AKIAIOSFODNN7EXAMPLE", "secret_key": "x" * 40}},
        ).json()
        aws = {
            "instance_name": "octo",
            "region": "us-east-1",
            "instance_type": "t3.micro",
            "key_pair_name": "octo",
            "security_group": "octo",
        }
        created = authenticated_client.post(
            f"{url}/connectors", json={"name": "aws", "credential_id": credential["id"], "config": aws}
        )
        assert created.status_code == 201, created.text

        response = authenticated_client.request("DELETE", url, json={"confirmation": "permanently delete"})

        assert response.status_code == 202
        assert authenticated_client.get(url).json()["pending_deletion"] is True
        listed = {p["id"]: p for p in authenticated_client.get("/api/v1/projects").json()["projects"]}
        assert listed[created_project["id"]]["pending_deletion"] is True
        refused = authenticated_client.post(
            f"{url}/connectors", json={"name": "more", "credential_id": credential["id"], "config": aws}
        )
        assert refused.status_code == 400 and "being deleted" in refused.json()["detail"]

    def test_delete_project_without_confirmation(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
    ) -> None:
        """Test deleting a project without proper confirmation fails."""
        project_id = created_project["id"]

        response = authenticated_client.request(
            "DELETE",
            f"/api/v1/projects/{project_id}",
            json={"confirmation": "wrong"},
        )

        assert response.status_code == 400
        assert "Confirmation required" in response.json()["detail"]
        assert authenticated_client.get(f"/api/v1/projects/{project_id}").status_code == 200

    def test_delete_project_not_found(self, authenticated_client: TestClient) -> None:
        """Test deleting a non-existent project."""
        response = authenticated_client.request(
            "DELETE",
            "/api/v1/projects/non-existent-id",
            json={"confirmation": "permanently delete"},
        )

        assert response.status_code == 404

    def test_create_project_with_mitm_mode(
        self,
        authenticated_client: TestClient,
        sample_project_data: dict[str, Any],
    ) -> None:
        """Test creating a project with MITM mode fields."""
        project_data = sample_project_data.copy()
        project_data["tls_mitm_mode"] = "match_ua"
        project_data["tls_mitm_engine"] = "curl_cffi"

        response = authenticated_client.post("/api/v1/projects", json=project_data)

        assert response.status_code == 201
        data = response.json()
        assert data["tls_mitm_mode"] == "match_ua"
        assert data["tls_mitm_engine"] == "curl_cffi"
        assert data["tls_mitm_browser"] is None

    def test_create_project_default_mitm_mode(
        self,
        authenticated_client: TestClient,
        sample_project_data: dict[str, Any],
    ) -> None:
        """Test that project defaults to MITM off."""
        response = authenticated_client.post("/api/v1/projects", json=sample_project_data)

        assert response.status_code == 201
        data = response.json()
        assert data["tls_mitm_mode"] == "off"
        assert data["tls_mitm_engine"] is None
        assert data["tls_mitm_browser"] is None

    def test_update_project_mitm_mode(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
    ) -> None:
        """Test updating MITM mode from off to override_ua."""
        project_id = created_project["id"]
        update_data = {
            "tls_mitm_mode": "override_ua",
            "tls_mitm_engine": "rnet",
            "tls_mitm_browser": "firefox",
        }

        response = authenticated_client.patch(f"/api/v1/projects/{project_id}", json=update_data)

        assert response.status_code == 200
        data = response.json()
        assert data["tls_mitm_mode"] == "override_ua"
        assert data["tls_mitm_engine"] == "rnet"
        assert data["tls_mitm_browser"] == "firefox"

    def test_refused_mitm_edit_leaves_the_project_as_it_was(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
    ) -> None:
        """Validation runs on a copy: a refused edit changes nothing, not even the fields it set first."""
        url = f"/api/v1/projects/{created_project['id']}"

        response = authenticated_client.patch(url, json={"name": "Renamed", "tls_mitm_mode": "match_ua"})

        assert response.status_code == 400
        assert response.json()["detail"] == "tls_mitm_engine is required when tls_mitm_mode is 'match_ua'"
        data = authenticated_client.get(url).json()
        assert (data["name"], data["tls_mitm_mode"]) == (created_project["name"], "off")

    def test_list_projects_with_data(
        self,
        authenticated_client: TestClient,
        sample_project_data: dict[str, Any],
    ) -> None:
        """Test listing projects when some exist."""
        # Get initial count (includes default project from migrations)
        initial_response = authenticated_client.get("/api/v1/projects")
        initial_count = initial_response.json()["total"]

        # Create multiple projects with unique usernames
        for i in range(3):
            unique_id = uuid.uuid4().hex[:8]
            project_data = sample_project_data.copy()
            project_data["name"] = f"Project {i} {unique_id}"
            project_data["username"] = f"user{i}_{unique_id}"
            authenticated_client.post("/api/v1/projects", json=project_data)

        response = authenticated_client.get("/api/v1/projects")

        assert response.status_code == 200
        data = response.json()
        # Should have 3 more projects than initial count
        assert data["total"] == initial_count + 3
        assert len(data["projects"]) == initial_count + 3


class TestProjectJobs:
    """What a project write asks the workers for."""

    def test_a_location_rule_edit_asks_for_a_reattribution_of_the_project(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
    ) -> None:
        project_id = created_project["id"]
        url = f"/api/v1/projects/{project_id}"

        assert authenticated_client.patch(url, json={"description": "No judgement change"}).status_code == 200
        assert f"project:{project_id}" not in queued_jobs(authenticated_client, JobKind.REATTRIBUTE)

        response = authenticated_client.patch(url, json={"location_contradicted": "refuse"})

        assert response.status_code == 200
        assert response.json()["location_contradicted"] == "refuse"
        assert f"project:{project_id}" in queued_jobs(authenticated_client, JobKind.REATTRIBUTE)


class TestProjectRoleAccess:
    """Tests for role-based access control on project endpoints."""

    def test_viewer_can_list_projects(self, viewer_client: TestClient) -> None:
        """Test that viewers can list projects."""
        response = viewer_client.get("/api/v1/projects")
        assert response.status_code == 200

    def test_viewer_cannot_create_project(self, viewer_client: TestClient) -> None:
        """Test that viewers cannot create projects."""
        response = viewer_client.post(
            "/api/v1/projects",
            json={
                "name": "Viewer Project",
                "username": "viewerproject",
                "password": "pass123",
            },
        )
        assert response.status_code == 403

    def test_viewer_cannot_update_project(self, viewer_client: TestClient) -> None:
        """Test that viewers cannot update projects."""
        response = viewer_client.patch(
            "/api/v1/projects/some-project-id",
            json={"name": "Updated"},
        )
        assert response.status_code == 403

    def test_viewer_cannot_delete_project(self, viewer_client: TestClient) -> None:
        """Test that viewers cannot delete projects."""
        response = viewer_client.request(
            "DELETE",
            "/api/v1/projects/some-project-id",
            json={"confirmation": "permanently delete"},
        )
        assert response.status_code == 403

    def test_editor_can_create_project(self, editor_client: TestClient) -> None:
        """Test that editors can create projects."""
        unique_id = uuid.uuid4().hex[:8]
        response = editor_client.post(
            "/api/v1/projects",
            json={
                "name": f"Editor Project {unique_id}",
                "username": f"editorproject_{unique_id}",
                "password": "pass123",
            },
        )
        assert response.status_code == 201



class TestCaCertificate:
    """GET /projects/ca-certificate: the CA the gateways generate on the volume they share, for a client's trust store."""

    PEM = b"-----BEGIN CERTIFICATE-----\nMIIBtest\n-----END CERTIFICATE-----\n"

    @pytest.fixture
    def test_settings(self, test_settings: Settings, tmp_path: Path) -> Settings:
        test_settings.tls_mitm_ca_cert_path = str(tmp_path / "ca" / "octoprox-ca.crt")
        return test_settings

    def test_not_found_until_a_gateway_wrote_it_then_the_file(
        self, viewer_client: TestClient, test_settings: Settings
    ) -> None:
        response = viewer_client.get("/api/v1/projects/ca-certificate")
        assert (response.status_code, response.json()) == (404, {"detail": "CA certificate not found"})

        path = Path(test_settings.tls_mitm_ca_cert_path)
        path.parent.mkdir(parents=True)
        path.write_bytes(self.PEM)
        response = viewer_client.get("/api/v1/projects/ca-certificate")

        assert (response.status_code, response.content) == (200, self.PEM)
        assert response.headers["content-type"] == "application/x-pem-file"
        assert response.headers["content-disposition"] == 'attachment; filename="octoprox-ca.crt"'
        assert response.headers["content-length"] == str(len(self.PEM))
        assert "etag" in response.headers and "last-modified" in response.headers


class TestConnectInfo:
    """GET /projects/{id}/connect: the username for a place and session, read as the proxy reads it."""

    def _get(self, client: TestClient, project: dict[str, Any], **params: str) -> dict[str, Any]:
        response = client.get(f"/api/v1/projects/{project['id']}/connect", params=params)
        assert response.status_code == 200
        return response.json()

    def test_plain_username_and_default_endpoint(
        self, authenticated_client: TestClient, created_project: dict[str, Any], test_settings: Settings
    ) -> None:
        data = self._get(authenticated_client, created_project)
        assert data["username"] == created_project["username"]
        assert data["location"] is None and data["sessid"] is None and data["error"] is None
        assert data["endpoint"] == {"scheme": "http", "host": None, "port": test_settings.proxy_port}
        assert data["socks"] == {"host": None, "port": test_settings.proxy_port}
        assert data["routes"] == [] and data["places"] == [] and data["countries"] == []
        assert data["any_country"] is False

    def test_place_and_session_are_normalised(
        self, authenticated_client: TestClient, created_project: dict[str, Any]
    ) -> None:
        data = self._get(authenticated_client, created_project, country="uk", state="ENG", city="City of London", sessid=" job-1 ")
        assert data["username"] == f"{created_project['username']}-cc-gb-st-eng-city-london-sessid-job-1"
        assert data["location"] == {"country": "GB", "state": "ENG", "city": "london"}
        assert data["sessid"] == "job-1" and data["error"] is None

    def test_refusals_are_the_proxy_messages(
        self, authenticated_client: TestClient, created_project: dict[str, Any]
    ) -> None:
        username = created_project["username"]
        data = self._get(authenticated_client, created_project, state="ny")
        assert data["error"] == LOCATION_NEEDS_COUNTRY and data["username"] == f"{username}-st-ny"
        assert self._get(authenticated_client, created_project, country="usa")["error"] == LOCATION_INVALID_COUNTRY
        assert "cannot contain -cc-" in self._get(authenticated_client, created_project, sessid="a-cc-de")["error"]
        assert "cannot contain -cc-" in self._get(authenticated_client, created_project, country="us", city="x-sessid-y")["error"]
        # A delimiter formed with the dash around a value: "-sessid-st-ny" would read as state NY with no session.
        assert "cannot contain -cc-" in self._get(authenticated_client, created_project, country="us", sessid="st-ny")["error"]
        assert "cannot contain -cc-" in self._get(authenticated_client, created_project, country="us", city="paris-st", sessid="1")["error"]
        assert "-prxy- or -tag-" in self._get(authenticated_client, created_project, sessid="a-prxy-b")["error"]
        # A tag names a request for exit reports: a session ID holding one would lose part of itself to it.
        assert "-prxy- or -tag-" in self._get(authenticated_client, created_project, sessid="a-tag-b")["error"]
        # At the end of the username nothing follows, so a trailing "-cc" is only part of the session ID.
        data = self._get(authenticated_client, created_project, sessid="job-cc")
        assert data["error"] is None and data["username"] == f"{username}-sessid-job-cc"
        data = self._get(authenticated_client, created_project, sessid="a:b")
        assert data["error"] == "A session ID cannot contain a colon" and data["routes"] == []

    def test_a_tag_is_composed_last_and_refused_as_a_session_is(
        self, authenticated_client: TestClient, created_project: dict[str, Any]
    ) -> None:
        username = created_project["username"]
        data = self._get(authenticated_client, created_project, country="us", sessid="s1", tag=" job-42 ")
        assert (data["username"], data["error"]) == (f"{username}-cc-us-sessid-s1-tag-job-42", None)
        data = self._get(authenticated_client, created_project, tag="a:b")
        assert (data["error"], data["routes"]) == ("A tag cannot contain a colon", [])
        assert data["username"] == f"{username}-tag-a:b"
        assert "cannot contain -cc-" in self._get(authenticated_client, created_project, tag="x-sessid-y")["error"]

    def test_routes_preview_the_pool_as_a_gateway_would_route_it(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
        created_connector: dict[str, Any],
    ) -> None:
        """The preview compiles the project's rows and quarantines now: a healthy row routes, a quarantined one does not."""
        proxy = _add_proxy(authenticated_client, created_connector["id"], ProxyStatus.HEALTHY)
        _add_proxy(authenticated_client, created_connector["id"], ProxyStatus.UNHEALTHY)

        routes = self._get(authenticated_client, created_project)["routes"]
        assert routes == [
            {
                "connector_id": created_connector["id"],
                "connector_name": created_connector["name"],
                "dynamic": False,
                "on_demand": False,
                "udp": False,
                "proxies": 1,
                "share": 1.0,
            }
        ]

        redis = api_runtime(authenticated_client).redis_client
        on_app_loop(authenticated_client, redis.client.zadd, QUARANTINE_KEY, {proxy.id: time.time() + 600})
        assert self._get(authenticated_client, created_project)["routes"] == []

    def test_routes_mark_the_connectors_that_take_http3(
        self, authenticated_client: TestClient, created_project: dict[str, Any]
    ) -> None:
        """A connector with HTTP/3 on whose proxy type declares a UDP relay takes UDP, and with it off takes none."""
        if authenticated_client.get("/api/v1/providers/udpvendor").status_code == 404:
            assert authenticated_client.post("/api/v1/providers", json={"spec": UDP_VENDOR_SPEC}).status_code == 201
        url = f"/api/v1/projects/{created_project['id']}"
        credential = authenticated_client.post(
            f"{url}/credentials",
            json={"name": "UDP vendor", "type": "udpvendor", "config": {"proxy_type": "res", "username": "u", "password": "p"}},
        ).json()
        connector = authenticated_client.post(
            f"{url}/connectors",
            json={"name": "HTTP/3 pool", "credential_id": credential["id"], "config": {"num_proxies": 1}, "udp_enabled": True},
        ).json()
        _add_proxy(authenticated_client, connector["id"], ProxyStatus.HEALTHY)

        on = [(route["connector_name"], route["udp"]) for route in self._get(authenticated_client, created_project)["routes"]]
        authenticated_client.patch(f"{url}/connectors/{connector['id']}", json={"udp_enabled": False})
        off = [(route["connector_name"], route["udp"]) for route in self._get(authenticated_client, created_project)["routes"]]

        assert (on, off) == ([("HTTP/3 pool", True)], [("HTTP/3 pool", False)])

    def test_not_found(self, authenticated_client: TestClient) -> None:
        assert authenticated_client.get("/api/v1/projects/non-existent-id/connect").status_code == 404

    def test_a_project_username_holding_a_delimiter_is_refused_first(
        self, authenticated_client: TestClient, sample_project_data: dict[str, Any]
    ) -> None:
        """The proxy would read part of such a username as a parameter, whatever the values asked for."""
        project = authenticated_client.post(
            "/api/v1/projects", json={**sample_project_data, "username": f"team-cc-{uuid.uuid4().hex[:6]}"}
        ).json()
        data = self._get(authenticated_client, project, sessid="a:b")
        assert data["error"] == (
            "The project username contains a reserved delimiter (-cc-, -st-, -city-, -sessid-, -prxy- or -tag-), so the"
            " proxy cannot read it"
        )
        assert (data["username"], data["routes"]) == (f"{project['username']}-sessid-a:b", [])
        response = authenticated_client.get("/api/v1/projects/non-existent-id/connect")
        assert (response.status_code, response.json()) == (404, {"detail": "Project not found"})

    def test_viewer_can_read_it(self, viewer_client: TestClient) -> None:
        assert viewer_client.get("/api/v1/projects/non-existent-id/connect").status_code == 404


class TestConfiguredConnectEndpoint:
    """GET /projects/{id}/connect names the proxy and SOCKS5 endpoints this install was started with."""

    @pytest.fixture(params=[
        (
            "http://proxy.example.com:18080",
            "",
            {"scheme": "http", "host": "proxy.example.com", "port": 18080},
            {"host": "proxy.example.com", "port": 18080},
        ),
        # A TLS load balancer in front of the listener, on the default port: it carries no SOCKS5.
        ("https://proxy.example.com", "", {"scheme": "https", "host": "proxy.example.com", "port": None}, None),
        (
            "https://proxy.example.com",
            "socks5h://octoprox-gateway:8080",
            {"scheme": "https", "host": "proxy.example.com", "port": None},
            {"host": "octoprox-gateway", "port": 8080},
        ),
    ])
    def endpoint(self, request: pytest.FixtureRequest) -> tuple[str, str, dict[str, Any], dict[str, Any] | None]:
        """The public and SOCKS5 URLs configured, and the endpoints the page shows for them."""
        configured: tuple[str, str, dict[str, Any], dict[str, Any] | None] = request.param
        return configured

    @pytest.fixture
    def test_settings(
        self, test_settings: Settings, endpoint: tuple[str, str, dict[str, Any], dict[str, Any] | None]
    ) -> Settings:
        test_settings.proxy_public_url, test_settings.proxy_socks_url = endpoint[0], endpoint[1]
        return test_settings

    def test_configured_endpoint(
        self,
        authenticated_client: TestClient,
        created_project: dict[str, Any],
        endpoint: tuple[str, str, dict[str, Any], dict[str, Any] | None],
    ) -> None:
        response = authenticated_client.get(f"/api/v1/projects/{created_project['id']}/connect")
        assert response.status_code == 200
        assert (response.json()["endpoint"], response.json()["socks"]) == (endpoint[2], endpoint[3])


def _add_proxy(client: TestClient, connector_id: str, status: ProxyStatus) -> Proxy:
    """A proxy stored with ``status``, as a job adds one (the proxies routes are another module's)."""
    proxy = Proxy(host=f"{uuid.uuid4().hex[:8]}.example.com", port=8080, protocol=ProxyProtocol.HTTP,
                  connector_id=connector_id, status=status)
    on_app_loop(client, api_runtime(client).proxy_service.add, proxy)
    return proxy

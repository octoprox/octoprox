# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Tests for user management endpoints, and the audit entries of each change to a user."""

from typing import Any
from uuid import uuid4

from sqlalchemy import text
from starlette.testclient import TestClient

from api.core.config import Settings
from tests.conftest import api_runtime, on_app_loop
from tests.routes.test_auth import history, recorded, stored_audit_text


class TestUserCRUD:
    """Tests for admin user CRUD operations."""

    def test_list_users(self, authenticated_client: TestClient) -> None:
        """Test listing users as admin."""
        response = authenticated_client.get("/api/v1/users")
        assert response.status_code == 200
        data = response.json()
        assert "total" in data
        assert "users" in data
        # Should have at least the seeded admin user
        assert data["total"] >= 1

    def test_create_user(self, authenticated_client: TestClient) -> None:
        """Test creating a user as admin."""
        response = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "newuser",
                "email": "new@example.com",
                "password": "newpass123",
                "role": "editor",
            },
        )
        assert response.status_code == 201
        data = response.json()
        assert data["username"] == "newuser"
        assert data["email"] == "new@example.com"
        assert data["role"] == "editor"
        assert data["is_active"] is True
        assert "id" in data
        assert "password_hash" not in data

    def test_create_user_duplicate_username(self, authenticated_client: TestClient) -> None:
        """Test creating a user with duplicate username fails."""
        user_data = {
            "username": "dupuser",
            "email": "dup@example.com",
            "password": "pass123",
            "role": "viewer",
        }
        # Create first
        authenticated_client.post("/api/v1/users", json=user_data)
        # Try duplicate
        response = authenticated_client.post("/api/v1/users", json=user_data)
        assert response.status_code == 400
        assert "already exists" in response.json()["detail"]

    def test_get_user(self, authenticated_client: TestClient) -> None:
        """Test getting a user by ID."""
        # Create a user
        create_resp = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "getuser",
                "email": "get@example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        user_id = create_resp.json()["id"]

        response = authenticated_client.get(f"/api/v1/users/{user_id}")
        assert response.status_code == 200
        assert response.json()["username"] == "getuser"

    def test_update_user(self, authenticated_client: TestClient) -> None:
        """Test updating a user."""
        # Create a user
        create_resp = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "updateuser",
                "email": "update@example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        user_id = create_resp.json()["id"]

        response = authenticated_client.patch(
            f"/api/v1/users/{user_id}",
            json={"role": "editor", "email": "updated@example.com"},
        )
        assert response.status_code == 200
        assert response.json()["role"] == "editor"
        assert response.json()["email"] == "updated@example.com"

    def test_delete_user(self, authenticated_client: TestClient) -> None:
        """Test deleting a user."""
        # Create a user
        create_resp = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "deleteuser",
                "email": "delete@example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        user_id = create_resp.json()["id"]

        response = authenticated_client.delete(f"/api/v1/users/{user_id}")
        assert response.status_code == 204

        # Verify deletion
        response = authenticated_client.get(f"/api/v1/users/{user_id}")
        assert response.status_code == 404

    def test_cannot_delete_self(self, authenticated_client: TestClient) -> None:
        """Test that admin cannot delete their own account."""
        # The admin's user_id from JWT is "test-admin-id"
        response = authenticated_client.delete("/api/v1/users/test-admin-id")
        assert response.status_code == 400
        assert "Cannot delete your own account" in response.json()["detail"]

    def test_get_nonexistent_user(self, authenticated_client: TestClient) -> None:
        """Test getting a user that doesn't exist."""
        response = authenticated_client.get("/api/v1/users/nonexistent-id")
        assert response.status_code == 404


class TestUserEmailUniqueness:
    """Tests for email uniqueness enforcement."""

    def test_create_user_duplicate_email(self, authenticated_client: TestClient) -> None:
        """Test creating a user with a duplicate email fails."""
        authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "emailuser1",
                "email": "shared@example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        response = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "emailuser2",
                "email": "shared@example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        assert response.status_code == 400
        assert "Email" in response.json()["detail"]
        assert "already exists" in response.json()["detail"]

    def test_create_users_with_empty_email(self, authenticated_client: TestClient) -> None:
        """Test that multiple users can have empty emails."""
        resp1 = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "noemail1",
                "email": "",
                "password": "pass123",
                "role": "viewer",
            },
        )
        resp2 = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "noemail2",
                "email": "",
                "password": "pass123",
                "role": "viewer",
            },
        )
        assert resp1.status_code == 201
        assert resp2.status_code == 201

    def test_update_user_duplicate_email(self, authenticated_client: TestClient) -> None:
        """Test updating a user to a taken email fails."""
        authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "emailowner",
                "email": "taken@example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        create_resp = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "emailchanger",
                "email": "original@example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        user_id = create_resp.json()["id"]

        response = authenticated_client.patch(
            f"/api/v1/users/{user_id}",
            json={"email": "taken@example.com"},
        )
        assert response.status_code == 400
        assert "already exists" in response.json()["detail"]

    def test_update_user_same_email_ok(self, authenticated_client: TestClient) -> None:
        """Test updating a user keeping the same email succeeds."""
        create_resp = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "keepemail",
                "email": "keep@example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        user_id = create_resp.json()["id"]

        response = authenticated_client.patch(
            f"/api/v1/users/{user_id}",
            json={"email": "keep@example.com"},
        )
        assert response.status_code == 200
        assert response.json()["email"] == "keep@example.com"

    def test_update_user_clear_email_ok(self, authenticated_client: TestClient) -> None:
        """Test clearing a user's email to empty succeeds."""
        create_resp = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "clearemail",
                "email": "clear@example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        user_id = create_resp.json()["id"]

        response = authenticated_client.patch(
            f"/api/v1/users/{user_id}",
            json={"email": ""},
        )
        assert response.status_code == 200
        assert response.json()["email"] == ""


class TestUserEmailValidation:
    """Tests for email format validation."""

    def test_create_user_invalid_email_no_domain(self, authenticated_client: TestClient) -> None:
        """Test that creating a user with an invalid email (no domain) fails."""
        response = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "bademail1",
                "email": "notanemail",
                "password": "pass123",
                "role": "viewer",
            },
        )
        assert response.status_code == 422

    def test_create_user_invalid_email_no_tld(self, authenticated_client: TestClient) -> None:
        """Test that creating a user with an email missing TLD fails."""
        response = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "bademail2",
                "email": "user@domain",
                "password": "pass123",
                "role": "viewer",
            },
        )
        assert response.status_code == 422

    def test_create_user_invalid_email_spaces(self, authenticated_client: TestClient) -> None:
        """Test that creating a user with spaces in email fails."""
        response = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "bademail3",
                "email": "user @example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        assert response.status_code == 422

    def test_create_user_valid_email(self, authenticated_client: TestClient) -> None:
        """Test that valid emails are accepted."""
        response = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "goodemail",
                "email": "valid.user+tag@sub.example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        assert response.status_code == 201
        assert response.json()["email"] == "valid.user+tag@sub.example.com"

    def test_create_user_empty_email_still_allowed(self, authenticated_client: TestClient) -> None:
        """Test that empty email (opting out) is still allowed."""
        response = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "noemailval",
                "email": "",
                "password": "pass123",
                "role": "viewer",
            },
        )
        assert response.status_code == 201

    def test_create_user_email_whitespace_trimmed(self, authenticated_client: TestClient) -> None:
        """Test that whitespace around email is trimmed."""
        response = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "trimmed",
                "email": "  trimmed@example.com  ",
                "password": "pass123",
                "role": "viewer",
            },
        )
        assert response.status_code == 201
        assert response.json()["email"] == "trimmed@example.com"

    def test_update_user_invalid_email(self, authenticated_client: TestClient) -> None:
        """Test that updating to an invalid email fails."""
        create_resp = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "updatebademail",
                "email": "good@example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        user_id = create_resp.json()["id"]

        response = authenticated_client.patch(
            f"/api/v1/users/{user_id}",
            json={"email": "not-valid"},
        )
        assert response.status_code == 422


class TestUserSelfEndpoints:
    """Tests for user self-service endpoints."""

    def test_get_self(self, authenticated_client: TestClient) -> None:
        """Test getting own profile.

        Note: This uses the JWT user_id which may not match a real DB user
        (the admin was seeded, but with a different ID than 'test-admin-id').
        The endpoint should still handle this gracefully.
        """
        response = authenticated_client.get("/api/v1/users/me")
        # May be 404 if the JWT user_id doesn't match a DB user
        assert response.status_code in (200, 404)


class TestUserAccessControl:
    """Tests for user management access control."""

    def test_editor_cannot_list_users(self, editor_client: TestClient) -> None:
        """Test that editors cannot list users."""
        response = editor_client.get("/api/v1/users")
        assert response.status_code == 403

    def test_viewer_cannot_list_users(self, viewer_client: TestClient) -> None:
        """Test that viewers cannot list users."""
        response = viewer_client.get("/api/v1/users")
        assert response.status_code == 403

    def test_editor_cannot_create_user(self, editor_client: TestClient) -> None:
        """Test that editors cannot create users."""
        response = editor_client.post(
            "/api/v1/users",
            json={
                "username": "unauthorized",
                "email": "no@example.com",
                "password": "pass123",
                "role": "viewer",
            },
        )
        assert response.status_code == 403

    def test_unauthenticated_cannot_list_users(self, async_client: TestClient) -> None:
        """Test that unauthenticated users cannot list users."""
        response = async_client.get("/api/v1/users")
        assert response.status_code == 401

    def test_editor_cannot_invite_user(self, editor_client: TestClient) -> None:
        """Test that editors cannot invite users."""
        response = editor_client.post(
            "/api/v1/users/invite",
            json={
                "username": "noaccess",
                "email": "no@example.com",
                "role": "viewer",
            },
        )
        assert response.status_code == 403


class TestUserInviteFlow:
    """Tests for the invite link user creation flow."""

    def test_invite_user(self, authenticated_client: TestClient) -> None:
        """Test creating a user via invite link."""
        response = authenticated_client.post(
            "/api/v1/users/invite",
            json={
                "username": "invitee",
                "email": "invitee@example.com",
                "role": "editor",
            },
        )
        assert response.status_code == 201
        data = response.json()
        assert data["user"]["username"] == "invitee"
        assert data["user"]["email"] == "invitee@example.com"
        assert data["user"]["role"] == "editor"
        assert data["user"]["has_password"] is False
        assert "invite_url" in data
        assert "/set-password/" in data["invite_url"]

    def test_invite_user_has_password_false_in_list(self, authenticated_client: TestClient) -> None:
        """Test that invited users show has_password=False in list."""
        authenticated_client.post(
            "/api/v1/users/invite",
            json={"username": "invitelist", "role": "viewer"},
        )
        response = authenticated_client.get("/api/v1/users")
        users = response.json()["users"]
        invited = [u for u in users if u["username"] == "invitelist"]
        assert len(invited) == 1
        assert invited[0]["has_password"] is False

    def test_invite_user_duplicate_username(self, authenticated_client: TestClient) -> None:
        """Test that inviting a user with a duplicate username fails."""
        authenticated_client.post(
            "/api/v1/users/invite",
            json={"username": "dupinvite", "role": "viewer"},
        )
        response = authenticated_client.post(
            "/api/v1/users/invite",
            json={"username": "dupinvite", "role": "viewer"},
        )
        assert response.status_code == 400
        assert "already exists" in response.json()["detail"]

    def test_invite_user_duplicate_email(self, authenticated_client: TestClient) -> None:
        """Test that inviting a user with a duplicate email fails."""
        authenticated_client.post(
            "/api/v1/users/invite",
            json={"username": "invitemail1", "email": "shared-invite@example.com", "role": "viewer"},
        )
        response = authenticated_client.post(
            "/api/v1/users/invite",
            json={"username": "invitemail2", "email": "shared-invite@example.com", "role": "viewer"},
        )
        assert response.status_code == 400
        assert "already exists" in response.json()["detail"]

    def test_set_password_with_invite_token(self, authenticated_client: TestClient) -> None:
        """Test setting password via invite token returns a JWT."""
        invite_resp = authenticated_client.post(
            "/api/v1/users/invite",
            json={"username": "setpwuser", "email": "setpw@example.com", "role": "viewer"},
        )
        invite_url = invite_resp.json()["invite_url"]
        token = invite_url.split("/set-password/")[1]

        # Set password (endpoint is public, works with any client)
        response = authenticated_client.post(
            "/api/v1/auth/set-password",
            json={"token": token, "password": "mypassword123"},
        )
        assert response.status_code == 200
        data = response.json()
        assert "access_token" in data
        assert data["token_type"] == "bearer"

    def test_set_password_user_has_password_after(self, authenticated_client: TestClient) -> None:
        """Test that after setting password, has_password becomes True."""
        invite_resp = authenticated_client.post(
            "/api/v1/users/invite",
            json={"username": "pwcheck", "role": "viewer"},
        )
        invite_url = invite_resp.json()["invite_url"]
        user_id = invite_resp.json()["user"]["id"]
        token = invite_url.split("/set-password/")[1]

        authenticated_client.post(
            "/api/v1/auth/set-password",
            json={"token": token, "password": "mypassword123"},
        )

        user_resp = authenticated_client.get(f"/api/v1/users/{user_id}")
        assert user_resp.json()["has_password"] is True

    def test_set_password_invalid_token(self, authenticated_client: TestClient) -> None:
        """Test that an invalid invite token returns 404."""
        response = authenticated_client.post(
            "/api/v1/auth/set-password",
            json={"token": "nonexistent-token", "password": "pass123"},
        )
        assert response.status_code == 404

    def test_set_password_token_consumed(self, authenticated_client: TestClient) -> None:
        """Test that an invite token can only be used once."""
        invite_resp = authenticated_client.post(
            "/api/v1/users/invite",
            json={"username": "onceonly", "role": "viewer"},
        )
        token = invite_resp.json()["invite_url"].split("/set-password/")[1]

        # First use
        resp1 = authenticated_client.post(
            "/api/v1/auth/set-password",
            json={"token": token, "password": "pass123"},
        )
        assert resp1.status_code == 200

        # Second use - token is consumed
        resp2 = authenticated_client.post(
            "/api/v1/auth/set-password",
            json={"token": token, "password": "pass456"},
        )
        assert resp2.status_code == 404

    def test_login_blocked_without_password(self, authenticated_client: TestClient) -> None:
        """Test that users without a password cannot login."""
        authenticated_client.post(
            "/api/v1/users/invite",
            json={"username": "nologin", "role": "viewer"},
        )
        response = authenticated_client.post(
            "/api/v1/auth/login",
            json={"username": "nologin", "password": "anything"},
        )
        assert response.status_code == 401

    def test_login_works_after_set_password(self, authenticated_client: TestClient) -> None:
        """Test that invited user can login after setting password."""
        invite_resp = authenticated_client.post(
            "/api/v1/users/invite",
            json={"username": "loginafter", "role": "viewer"},
        )
        token = invite_resp.json()["invite_url"].split("/set-password/")[1]

        authenticated_client.post(
            "/api/v1/auth/set-password",
            json={"token": token, "password": "mypass123"},
        )

        login_resp = authenticated_client.post(
            "/api/v1/auth/login",
            json={"username": "loginafter", "password": "mypass123"},
        )
        assert login_resp.status_code == 200
        assert "access_token" in login_resp.json()

    def test_reinvite_user(self, authenticated_client: TestClient) -> None:
        """Test regenerating an invite link for a pending user."""
        invite_resp = authenticated_client.post(
            "/api/v1/users/invite",
            json={"username": "reinvitee", "role": "viewer"},
        )
        user_id = invite_resp.json()["user"]["id"]
        old_token = invite_resp.json()["invite_url"].split("/set-password/")[1]

        # Reinvite
        reinvite_resp = authenticated_client.post(f"/api/v1/users/{user_id}/reinvite")
        assert reinvite_resp.status_code == 200
        new_url = reinvite_resp.json()["invite_url"]
        new_token = new_url.split("/set-password/")[1]
        assert new_token != old_token

        # Old token should no longer work
        old_resp = authenticated_client.post(
            "/api/v1/auth/set-password",
            json={"token": old_token, "password": "pass123"},
        )
        assert old_resp.status_code == 404

        # New token should work
        new_resp = authenticated_client.post(
            "/api/v1/auth/set-password",
            json={"token": new_token, "password": "pass123"},
        )
        assert new_resp.status_code == 200

    def test_reinvite_user_already_has_password(
        self, authenticated_client: TestClient
    ) -> None:
        """Test that reinviting a user who already has a password fails."""
        create_resp = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "haspass",
                "password": "pass123",
                "role": "viewer",
            },
        )
        user_id = create_resp.json()["id"]

        response = authenticated_client.post(f"/api/v1/users/{user_id}/reinvite")
        assert response.status_code == 400
        assert "already has a password" in response.json()["detail"]

    def test_create_with_password_has_password_true(
        self, authenticated_client: TestClient
    ) -> None:
        """Test that users created with password have has_password=True."""
        response = authenticated_client.post(
            "/api/v1/users",
            json={
                "username": "withpass",
                "password": "pass123",
                "role": "viewer",
            },
        )
        assert response.status_code == 201
        assert response.json()["has_password"] is True


class TestEmailCase:
    """Addresses are stored lowercase, so one address is one user whatever the typing."""

    def test_create_lowercases_and_refuses_a_case_variant(self, authenticated_client: TestClient) -> None:
        created = authenticated_client.post(
            "/api/v1/users", json={"username": "case1", "email": "Jane.Doe@Example.COM", "password": "pass123"}
        )
        assert created.status_code == 201, created.text
        assert created.json()["email"] == "jane.doe@example.com"
        duplicate = authenticated_client.post(
            "/api/v1/users/invite", json={"username": "case2", "email": "JANE.DOE@example.com"}
        )
        assert duplicate.status_code == 400
        assert "already exists" in duplicate.json()["detail"]
        authenticated_client.request("DELETE", f"/api/v1/users/{created.json()['id']}")

    def test_update_lowercases(self, authenticated_client: TestClient) -> None:
        user = authenticated_client.post(
            "/api/v1/users", json={"username": "case3", "email": "", "password": "pass123"}
        ).json()
        updated = authenticated_client.patch(f"/api/v1/users/{user['id']}", json={"email": "Case3@Example.com"})
        assert updated.status_code == 200
        assert updated.json()["email"] == "case3@example.com"
        authenticated_client.request("DELETE", f"/api/v1/users/{user['id']}")


class TestSetPasswordWithoutOne:
    """A user with no password (signed in through a provider or an invite) sets one without a current password."""

    def test_first_password_needs_no_current_then_the_next_does(
        self, authenticated_client: TestClient, test_settings: Settings
    ) -> None:
        from api.core.session_tokens import create_jwt

        user = authenticated_client.post(
            "/api/v1/users/invite", json={"username": "sso-only", "email": "sso-only@example.com", "role": "viewer"}
        ).json()["user"]
        assert user["has_password"] is False
        # A session for that user, as a provider sign-in would issue it.
        token = create_jwt(
            payload={"sub": "sso-only", "user_id": user["id"], "role": "viewer"},
            secret=test_settings.jwt_secret,
            expiry_hours=test_settings.jwt_expiry_hours,
        )
        headers = {"Authorization": f"Bearer {token}"}

        first = authenticated_client.patch("/api/v1/users/me", json={"password": "first-pass"}, headers=headers)
        assert first.status_code == 200, first.text
        assert first.json()["has_password"] is True
        assert authenticated_client.post(
            "/api/v1/auth/login", json={"username": "sso-only", "password": "first-pass"}
        ).status_code == 200

        again = authenticated_client.patch("/api/v1/users/me", json={"password": "second-pass"}, headers=headers)
        assert again.status_code == 400
        assert "Current password" in again.json()["detail"]
        changed = authenticated_client.patch(
            "/api/v1/users/me", json={"password": "second-pass", "current_password": "first-pass"}, headers=headers
        )
        assert changed.status_code == 200
        authenticated_client.request("DELETE", f"/api/v1/users/{user['id']}")

    def test_a_token_cannot_set_a_password(self, authenticated_client: TestClient) -> None:
        user = authenticated_client.post("/api/v1/users/invite", json={"username": "bot-no-pass", "role": "viewer"}).json()["user"]
        secret = authenticated_client.post(f"/api/v1/users/{user['id']}/tokens", json={"name": "t"}).json()["token"]
        response = authenticated_client.patch(
            "/api/v1/users/me", json={"password": "sneaky"}, headers={"Authorization": f"Bearer {secret}"}
        )
        assert response.status_code == 403
        authenticated_client.request("DELETE", f"/api/v1/users/{user['id']}")

    def test_an_admin_token_cannot_set_a_password_or_mint_a_link_either(self, authenticated_client: TestClient) -> None:
        """The admin routes are not a side door for a leaked admin token."""
        admin = authenticated_client.post(
            "/api/v1/users/invite", json={"username": "admin-no-pass", "role": "admin"}
        ).json()["user"]
        secret = authenticated_client.post(f"/api/v1/users/{admin['id']}/tokens", json={"name": "t"}).json()["token"]
        headers = {"Authorization": f"Bearer {secret}"}

        on_self = authenticated_client.patch(f"/api/v1/users/{admin['id']}", json={"password": "sneaky"}, headers=headers)
        assert on_self.status_code == 403
        link = authenticated_client.post(f"/api/v1/users/{admin['id']}/reinvite", headers=headers)
        assert link.status_code == 403
        # Other admin edits still work from a token.
        rename = authenticated_client.patch(f"/api/v1/users/{admin['id']}", json={"email": "a@example.com"}, headers=headers)
        assert rename.status_code == 200, rename.text
        assert authenticated_client.get("/api/v1/users/me", headers=headers).json()["has_password"] is False
        authenticated_client.request("DELETE", f"/api/v1/users/{admin['id']}")

    def test_admin_setting_a_password_consumes_the_invite_link(self, authenticated_client: TestClient) -> None:
        invite = authenticated_client.post("/api/v1/users/invite", json={"username": "invited-then-set", "role": "viewer"}).json()
        user_id = invite["user"]["id"]
        link_token = invite["invite_url"].split("/set-password/")[1]

        assert authenticated_client.patch(f"/api/v1/users/{user_id}", json={"password": "by-admin"}).status_code == 200
        stale = authenticated_client.post("/api/v1/auth/set-password", json={"token": link_token, "password": "hijack"})
        assert stale.status_code == 404
        assert authenticated_client.post(
            "/api/v1/auth/login", json={"username": "invited-then-set", "password": "by-admin"}
        ).status_code == 200
        authenticated_client.request("DELETE", f"/api/v1/users/{user_id}")


def _password_hash(client: TestClient, user_id: str) -> str:
    """The user's stored password hash, read straight from the app's Postgres."""

    async def read() -> str:
        async with api_runtime(client).session_factory() as session:
            result = await session.execute(text("SELECT password_hash FROM users WHERE id = :id"), {"id": user_id})
            return str(result.scalar_one())

    return on_app_loop(client, read)


class TestHistory:
    """Each change to a user is recorded, the password and the invite link only as set, changed or cleared."""

    def test_a_users_life_is_recorded_field_by_field(self, authenticated_client: TestClient) -> None:
        client = authenticated_client
        name = f"audited-{uuid4().hex[:8]}"
        created = client.post(
            "/api/v1/users",
            json={"username": name, "email": f"{name}@example.com", "password": "first-pass-1", "role": "viewer"},
        )
        user_id = created.json()["id"]
        assert client.patch(f"/api/v1/users/{user_id}", json={"role": "editor", "theme_preference": "dark"}).status_code == 200
        # Neither the theme nor a save without a change is recorded.
        assert client.patch(f"/api/v1/users/{user_id}", json={"theme_preference": "nord", "role": "editor"}).status_code == 200
        assert client.patch(f"/api/v1/users/{user_id}", json={"password": "second-pass-2"}).status_code == 200
        assert client.delete(f"/api/v1/users/{user_id}").status_code == 204

        entries = history(client, "user", user_id)

        assert [(e["action"], e["entity_name"], e["actor_id"], e["actor"]) for e in entries] == [
            (action, name, "test-admin-id", "testadmin") for action in ("created", "updated", "updated", "deleted")
        ]
        born, promoted, new_password, gone = (e["changes"] for e in entries)
        assert born == {
            "username": [None, name],
            "email": [None, f"{name}@example.com"],
            "role": [None, "viewer"],
            "kind": [None, "person"],
            "is_active": [None, True],
            "password": [None, "********"],
        }
        assert promoted == {"role": ["viewer", "editor"]}
        assert new_password == {"password": ["********", "********"]}
        assert gone == {
            "username": [name, None],
            "email": [f"{name}@example.com", None],
            "role": ["editor", None],
            "kind": ["person", None],
            "is_active": [True, None],
            "password": ["********", None],
        }
        assert entries[0]["request_id"] == created.headers["x-request-id"]
        assert entries[0]["project_id"] is None

    def test_an_invite_its_reissue_and_its_acceptance(self, authenticated_client: TestClient) -> None:
        client = authenticated_client
        name = f"invitee-{uuid4().hex[:8]}"
        user_id = client.post("/api/v1/users/invite", json={"username": name}).json()["user"]["id"]
        link = client.post(f"/api/v1/users/{user_id}/reinvite").json()["invite_url"].split("/set-password/")[1]
        accepted = client.post("/api/v1/auth/set-password", json={"token": link, "password": "invitee-pass-1"})
        assert accepted.status_code == 200, accepted.text

        invited, reissued, accepting = history(client, "user", user_id)

        assert invited["action"] == "invited"
        assert invited["changes"]["invite_token"] == [None, "********"]
        assert invited["changes"]["invite_token_expires_at"][0] is None
        assert "password" not in invited["changes"]
        assert (reissued["action"], reissued["actor"]) == ("invite_reissued", "testadmin")
        assert reissued["changes"]["invite_token"] == ["********", "********"]
        assert set(reissued["changes"]) <= {"invite_token", "invite_token_expires_at"}
        # The person accepting the link is the actor of the change it makes.
        assert (accepting["action"], accepting["actor_id"], accepting["actor"]) == ("updated", user_id, name)
        assert accepting["details"] == {"via": "invite"}
        assert accepting["request_id"] == accepted.headers["x-request-id"]
        expires = accepting["changes"].pop("invite_token_expires_at")
        assert expires[1] is None and expires[0] is not None
        assert accepting["changes"] == {"password": [None, "********"], "invite_token": ["********", None]}

    def test_a_users_own_edit_names_them(self, authenticated_client: TestClient, test_settings: Settings) -> None:
        from api.core.session_tokens import create_jwt

        client = authenticated_client
        name = f"self-{uuid4().hex[:8]}"
        user = client.post("/api/v1/users", json={"username": name, "password": "pass12345"}).json()
        token = create_jwt(
            payload={"sub": name, "user_id": user["id"], "role": "viewer"},
            secret=test_settings.jwt_secret,
            expiry_hours=test_settings.jwt_expiry_hours,
        )
        headers = {"Authorization": f"Bearer {token}"}
        assert client.patch("/api/v1/users/me", json={"email": f"{name}@example.com"}, headers=headers).status_code == 200
        # The theme alone changes nothing recorded.
        assert client.patch("/api/v1/users/me", json={"theme_preference": "dracula"}, headers=headers).status_code == 200

        [_created, edited] = history(client, "user", user["id"])

        assert (edited["actor_id"], edited["actor"], edited["details"]) == (user["id"], name, {})
        assert edited["changes"] == {"email": ["", f"{name}@example.com"]}

    def test_no_password_or_invite_link_is_ever_stored(self, authenticated_client: TestClient) -> None:
        client = authenticated_client
        invite = client.post("/api/v1/users/invite", json={"username": f"secret-{uuid4().hex[:8]}"}).json()
        user_id = invite["user"]["id"]
        first_link = invite["invite_url"].split("/set-password/")[1]
        second_link = client.post(f"/api/v1/users/{user_id}/reinvite").json()["invite_url"].split("/set-password/")[1]
        assert client.post("/api/v1/auth/set-password", json={"token": second_link, "password": "accepted-pass-1"}).status_code == 200
        first_hash = _password_hash(client, user_id)
        assert client.patch(f"/api/v1/users/{user_id}", json={"password": "changed-pass-2"}).status_code == 200
        second_hash = _password_hash(client, user_id)
        assert client.delete(f"/api/v1/users/{user_id}").status_code == 204

        stored = stored_audit_text(client, "user", user_id)

        assert [e["action"] for e in history(client, "user", user_id)] == [
            "invited", "invite_reissued", "updated", "updated", "deleted",
        ]
        for secret in (first_link, second_link, "accepted-pass-1", "changed-pass-2", first_hash, second_hash):
            assert secret not in stored

    def test_a_refused_change_records_nothing(self, authenticated_client: TestClient) -> None:
        client = authenticated_client
        taken = client.post("/api/v1/users", json={"username": f"taken-{uuid4().hex[:8]}", "password": "pass12345"}).json()
        user = client.post("/api/v1/users", json={"username": f"refused-{uuid4().hex[:8]}", "password": "pass12345"}).json()

        with recorded(client) as added:
            assert client.patch(f"/api/v1/users/{user['id']}", json={"username": taken["username"]}).status_code == 400
            assert client.post("/api/v1/users", json={"username": taken["username"], "password": "pass12345"}).status_code == 400
            assert client.delete("/api/v1/users/no-such-user").status_code == 404
            assert client.patch("/api/v1/users/no-such-user", json={"role": "admin"}).status_code == 404

        assert added == []


class TestLinkedSignIns:
    def test_unlinking_an_unknown_one_is_404(self, authenticated_client: TestClient) -> None:
        user = authenticated_client.post(
            "/api/v1/users", json={"username": f"unlinked-{uuid4().hex[:8]}", "password": "pass12345"}
        ).json()
        assert authenticated_client.delete(f"/api/v1/users/{user['id']}/identities/nope").status_code == 404
        assert authenticated_client.delete("/api/v1/users/me/identities/nope").status_code == 404


def _service_account(client: TestClient, role: str = "viewer", headers: dict[str, str] | None = None) -> dict[str, Any]:
    """A new service account with a name of its own, as the admin endpoint answers it."""
    response = client.post(
        "/api/v1/users/service-accounts", json={"username": f"bot-{uuid4().hex[:8]}", "role": role}, headers=headers
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


class TestServiceAccounts:
    """A service account has a name, a role and the tokens an admin issues it: never a password, an email or an
    invite link, and it stays a service account."""

    def test_an_admin_creates_one_from_a_name_and_a_role(self, authenticated_client: TestClient) -> None:
        client = authenticated_client
        name = f"bot-{uuid4().hex[:8]}"

        created = client.post("/api/v1/users/service-accounts", json={"username": name, "role": "editor"})

        assert created.status_code == 201, created.text
        account = created.json()
        fields = ("username", "email", "role", "kind", "is_active", "has_password", "sign_in_providers", "token_count")
        assert {field: account[field] for field in fields} == {
            "username": name,
            "email": "",
            "role": "editor",
            "kind": "service",
            "is_active": True,
            "has_password": False,
            "sign_in_providers": [],
            "token_count": 0,
        }
        assert account["token_last_used_at"] is None
        assert client.get(f"/api/v1/users/{account['id']}").json()["kind"] == "service"
        client.delete(f"/api/v1/users/{account['id']}")

    def test_the_role_defaults_to_viewer_and_a_taken_name_is_refused(self, authenticated_client: TestClient) -> None:
        client = authenticated_client
        name = f"bot-{uuid4().hex[:8]}"
        person = client.post("/api/v1/users", json={"username": f"person-{uuid4().hex[:8]}", "password": "pass12345"}).json()

        first = client.post("/api/v1/users/service-accounts", json={"username": name})
        again = client.post("/api/v1/users/service-accounts", json={"username": name})
        a_persons = client.post("/api/v1/users/service-accounts", json={"username": person["username"]})

        assert (first.status_code, first.json()["role"]) == (201, "viewer")
        assert [(r.status_code, r.json()["detail"]) for r in (again, a_persons)] == [
            (400, f"Username '{name}' already exists"),
            (400, f"Username '{person['username']}' already exists"),
        ]
        client.delete(f"/api/v1/users/{first.json()['id']}")
        client.delete(f"/api/v1/users/{person['id']}")

    def test_only_an_admin_creates_one(
        self, authenticated_client: TestClient, editor_auth_headers: dict[str, str], viewer_auth_headers: dict[str, str]
    ) -> None:
        for headers in (editor_auth_headers, viewer_auth_headers):
            response = authenticated_client.post(
                "/api/v1/users/service-accounts", json={"username": f"bot-{uuid4().hex[:8]}"}, headers=headers
            )
            assert response.status_code == 403

    def test_an_admins_token_may_create_one_but_not_issue_its_token(self, authenticated_client: TestClient) -> None:
        """The account alone is no way in; its first token is, and that needs a session."""
        client = authenticated_client
        admin = client.post(
            "/api/v1/users/invite", json={"username": f"provisioner-{uuid4().hex[:8]}", "role": "admin"}
        ).json()["user"]
        token = client.post(f"/api/v1/users/{admin['id']}/tokens", json={"name": "provisioning"}).json()
        headers = {"Authorization": f"Bearer {token['token']}"}

        account = _service_account(client, headers=headers)

        assert client.post(f"/api/v1/users/{account['id']}/tokens", json={"name": "t"}, headers=headers).status_code == 403
        [entry] = history(client, "user", account["id"])
        assert (entry["action"], entry["actor"], entry["details"]) == (
            "created", admin["username"], {"auth_token": "provisioning", "auth_token_id": token["api_token"]["id"]}
        )
        client.delete(f"/api/v1/users/{account['id']}")
        client.delete(f"/api/v1/users/{admin['id']}")

    def test_it_never_takes_a_password_an_email_or_an_invite_link(self, authenticated_client: TestClient) -> None:
        client = authenticated_client
        account = _service_account(client)
        url = f"/api/v1/users/{account['id']}"

        with recorded(client) as added:
            password = client.patch(url, json={"password": "sneaky-pass-1"})
            email = client.patch(url, json={"email": "bot@example.com"})
            link = client.post(f"{url}/reinvite")

        assert [(r.status_code, r.json()["detail"]) for r in (password, email, link)] == [
            (400, "A service account has no password: it uses API tokens"),
            (400, "A service account has no email: nobody signs in as it"),
            (400, "A service account has no password: it uses API tokens"),
        ]
        assert added == []
        client.delete(url)

    def test_its_name_role_and_active_flag_change_and_its_kind_does_not(self, authenticated_client: TestClient) -> None:
        client = authenticated_client
        account = _service_account(client)
        renamed = f"bot-{uuid4().hex[:8]}"

        # The empty email it already has is no change; a kind sent along is not a field of the edit.
        edited = client.patch(
            f"/api/v1/users/{account['id']}",
            json={"username": renamed, "role": "editor", "is_active": False, "email": "", "kind": "person"},
        )

        assert edited.status_code == 200, edited.text
        fields = ("username", "role", "is_active", "email", "kind")
        assert {field: edited.json()[field] for field in fields} == {
            "username": renamed, "role": "editor", "is_active": False, "email": "", "kind": "service",
        }
        assert client.get(f"/api/v1/users/{account['id']}").json()["kind"] == "service"
        client.delete(f"/api/v1/users/{account['id']}")

    def test_the_list_tells_the_kinds_apart_and_counts_each_ones_tokens(self, authenticated_client: TestClient) -> None:
        client = authenticated_client
        account = _service_account(client)
        person = client.post("/api/v1/users", json={"username": f"person-{uuid4().hex[:8]}", "password": "pass12345"}).json()
        secrets = [
            client.post(f"/api/v1/users/{account['id']}/tokens", json={"name": name}).json()["token"]
            for name in ("scraper", "spare")
        ]
        assert client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {secrets[0]}"}).status_code == 200

        listed = {user["id"]: user for user in client.get("/api/v1/users").json()["users"]}

        bot, someone = listed[account["id"]], listed[person["id"]]
        assert (bot["kind"], bot["token_count"]) == ("service", 2)
        assert bot["token_last_used_at"] is not None
        assert (someone["kind"], someone["token_count"], someone["token_last_used_at"]) == ("person", 0, None)
        # One user's answer counts them the same way.
        alone = client.get(f"/api/v1/users/{account['id']}").json()
        assert (alone["token_count"], alone["token_last_used_at"]) == (2, bot["token_last_used_at"])
        client.delete(f"/api/v1/users/{account['id']}")
        client.delete(f"/api/v1/users/{person['id']}")

    def test_its_creation_and_deletion_are_recorded_with_its_kind(self, authenticated_client: TestClient) -> None:
        client = authenticated_client
        account = _service_account(client)
        name = account["username"]
        assert client.delete(f"/api/v1/users/{account['id']}").status_code == 204

        entries = history(client, "user", account["id"])

        assert [(e["action"], e["actor"]) for e in entries] == [("created", "testadmin"), ("deleted", "testadmin")]
        born, gone = (e["changes"] for e in entries)
        assert born == {
            "username": [None, name], "role": [None, "viewer"], "kind": [None, "service"], "is_active": [None, True],
        }
        assert gone == {
            "username": [name, None], "role": ["viewer", None], "kind": ["service", None], "is_active": [True, None],
        }


def _session_for(client: TestClient, settings: Settings, user: dict[str, Any]) -> dict[str, str]:
    """A session JWT naming ``user``, as a sign-in would issue it."""
    from api.core.session_tokens import create_jwt

    token = create_jwt(
        payload={"sub": user["username"], "user_id": user["id"], "role": user["role"]},
        secret=settings.jwt_secret,
        expiry_hours=settings.jwt_expiry_hours,
    )
    return {"Authorization": f"Bearer {token}"}


class TestRefusals:
    """Each refusal's exact text, and which one answers when two apply."""

    def test_a_token_caller_is_refused_before_a_missing_user_is_looked_up(self, authenticated_client: TestClient) -> None:
        client = authenticated_client
        admin = client.post("/api/v1/users/invite", json={"username": f"order-{uuid4().hex[:8]}", "role": "admin"}).json()["user"]
        secret = client.post(f"/api/v1/users/{admin['id']}/tokens", json={"name": "t"}).json()["token"]
        headers = {"Authorization": f"Bearer {secret}"}

        refused = [
            client.post("/api/v1/users/no-such-user/tokens", json={"name": "t"}, headers=headers),
            client.post("/api/v1/users/no-such-user/reinvite", headers=headers),
            client.patch("/api/v1/users/no-such-user", json={"password": "sneaky-pass"}, headers=headers),
            client.post("/api/v1/users/me/tokens", json={"name": "t"}, headers=headers),
            client.patch("/api/v1/users/me", json={"password": "sneaky-pass"}, headers=headers),
        ]
        not_found = client.patch("/api/v1/users/no-such-user", json={"role": "viewer"}, headers=headers)

        assert [(r.status_code, r.json()) for r in refused] == [
            (403, {"detail": "Sign in to the UI or with a password to create tokens"}),
            (403, {"detail": "Sign in to the UI or with a password to send a set-password link"}),
            (403, {"detail": "Sign in to the UI or with a password to set a password"}),
            (403, {"detail": "Sign in to the UI or with a password to create tokens"}),
            (403, {"detail": "Sign in to the UI or with a password to set a password"}),
        ]
        assert (not_found.status_code, not_found.json()) == (404, {"detail": "User not found"})
        client.delete(f"/api/v1/users/{admin['id']}")

    def test_a_service_accounts_own_password_is_refused_as_a_service_account_not_as_a_token(
        self, authenticated_client: TestClient
    ) -> None:
        client = authenticated_client
        account = _service_account(client)
        secret = client.post(f"/api/v1/users/{account['id']}/tokens", json={"name": "t"}).json()["token"]

        response = client.patch(
            "/api/v1/users/me", json={"password": "sneaky-pass"}, headers={"Authorization": f"Bearer {secret}"}
        )

        assert (response.status_code, response.json()) == (
            400, {"detail": "A service account has no password: it uses API tokens"}
        )
        client.delete(f"/api/v1/users/{account['id']}")

    def test_what_is_not_found_says_what(self, authenticated_client: TestClient, test_settings: Settings) -> None:
        client = authenticated_client
        user = client.post("/api/v1/users", json={"username": f"nf-{uuid4().hex[:8]}", "password": "pass12345"}).json()
        ghost = _session_for(client, test_settings, {"id": "no-such-user", "username": "ghost", "role": "admin"})

        answers = [
            client.get("/api/v1/users/no-such-user"),
            client.get("/api/v1/users/no-such-user/tokens"),
            client.get("/api/v1/users/no-such-user/identities"),
            client.post("/api/v1/users/no-such-user/tokens", json={"name": "t"}),
            client.post("/api/v1/users/no-such-user/reinvite"),
            client.patch("/api/v1/users/no-such-user", json={"password": "a-new-pass"}),
            client.delete("/api/v1/users/no-such-user"),
            client.get("/api/v1/users/me", headers=ghost),
            client.patch("/api/v1/users/me", json={"theme_preference": "dark"}, headers=ghost),
            client.post("/api/v1/users/me/tokens", json={"name": "t"}, headers=ghost),
        ]
        tokens = [
            client.delete(f"/api/v1/users/{user['id']}/tokens/nope"),
            client.delete("/api/v1/users/me/tokens/nope"),
        ]
        identities = [
            client.delete(f"/api/v1/users/{user['id']}/identities/nope"),
            client.delete("/api/v1/users/me/identities/nope"),
        ]

        assert {(r.status_code, r.text) for r in answers} == {(404, '{"detail":"User not found"}')}
        assert {(r.status_code, r.text) for r in tokens} == {(404, '{"detail":"Token not found"}')}
        assert {(r.status_code, r.text) for r in identities} == {(404, '{"detail":"Linked sign-in not found"}')}
        client.delete(f"/api/v1/users/{user['id']}")

    def test_deleting_yourself_is_refused_before_anything_is_read(self, authenticated_client: TestClient) -> None:
        response = authenticated_client.delete("/api/v1/users/test-admin-id")
        assert (response.status_code, response.json()) == (400, {"detail": "Cannot delete your own account"})


class TestAnswers:
    """What a read or a write answers, field by field."""

    def test_a_session_naming_no_user_lists_no_tokens_and_no_sign_ins(
        self, authenticated_client: TestClient, test_settings: Settings
    ) -> None:
        ghost = _session_for(authenticated_client, test_settings, {"id": "no-such-user", "username": "ghost", "role": "viewer"})

        tokens = authenticated_client.get("/api/v1/users/me/tokens", headers=ghost)
        identities = authenticated_client.get("/api/v1/users/me/identities", headers=ghost)

        mcp = {"enabled": True, "url": None, "app_sign_in": False}
        assert (tokens.status_code, tokens.json()) == (200, {"tokens": [], "mcp": mcp})
        assert (identities.status_code, identities.json()) == (200, {"identities": []})

    def test_a_new_user_has_no_sign_ins_and_no_tokens(self, authenticated_client: TestClient) -> None:
        name = f"fresh-{uuid4().hex[:8]}"

        created = authenticated_client.post(
            "/api/v1/users", json={"username": name, "email": f"{name}@example.com", "password": "pass12345", "role": "editor"}
        ).json()

        assert {key: value for key, value in created.items() if key not in {"id", "created_at", "updated_at"}} == {
            "username": name,
            "email": f"{name}@example.com",
            "role": "editor",
            "kind": "person",
            "is_active": True,
            "has_password": True,
            "sign_in_providers": [],
            "token_count": 0,
            "token_last_used_at": None,
            "theme_preference": "light",
            "last_login_at": None,
        }
        assert authenticated_client.get(f"/api/v1/users/{created['id']}").json() == created
        authenticated_client.delete(f"/api/v1/users/{created['id']}")

    def test_the_list_is_oldest_first(self, authenticated_client: TestClient) -> None:
        made = [
            authenticated_client.post(
                "/api/v1/users", json={"username": f"order-{n}-{uuid4().hex[:8]}", "password": "pass12345"}
            ).json()["id"]
            for n in range(3)
        ]

        listed = authenticated_client.get("/api/v1/users").json()
        stamps = [user["created_at"] for user in listed["users"]]

        assert listed["total"] == len(listed["users"])
        assert stamps == sorted(stamps)
        assert [user["id"] for user in listed["users"] if user["id"] in made] == made
        for user_id in made:
            authenticated_client.delete(f"/api/v1/users/{user_id}")

    def test_an_edit_answers_the_profile_as_it_was_read_before_the_write_stamped_it(
        self, authenticated_client: TestClient, test_settings: Settings
    ) -> None:
        client = authenticated_client
        user = client.post("/api/v1/users", json={"username": f"stamp-{uuid4().hex[:8]}", "password": "pass12345"}).json()
        read = client.get(f"/api/v1/users/{user['id']}").json()["updated_at"]

        by_admin = client.patch(f"/api/v1/users/{user['id']}", json={"theme_preference": "dark"}).json()
        stamped = client.get(f"/api/v1/users/{user['id']}").json()["updated_at"]
        by_self = client.patch(
            "/api/v1/users/me", json={"theme_preference": "nord"}, headers=_session_for(client, test_settings, user)
        ).json()

        assert (by_admin["theme_preference"], by_admin["updated_at"]) == ("dark", read)
        assert stamped > read
        assert (by_self["theme_preference"], by_self["updated_at"]) == ("nord", stamped)
        assert client.get(f"/api/v1/users/{user['id']}").json()["updated_at"] > stamped
        client.delete(f"/api/v1/users/{user['id']}")

    def test_a_reissued_link_answers_the_profile_as_it_was_read(self, authenticated_client: TestClient) -> None:
        client = authenticated_client
        invited = client.post("/api/v1/users/invite", json={"username": f"relink-{uuid4().hex[:8]}"}).json()
        user = invited["user"]

        again = client.post(f"/api/v1/users/{user['id']}/reinvite").json()

        assert again["user"] == client.get(f"/api/v1/users/{user['id']}").json() | {"updated_at": user["updated_at"]}
        assert again["invite_url"] != invited["invite_url"]
        assert again["invite_url"].startswith("http://testserver/set-password/")
        client.delete(f"/api/v1/users/{user['id']}")

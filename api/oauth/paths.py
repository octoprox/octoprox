# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""App sign-in's endpoints: exact paths, since ``/oauth/consent`` is a page of the web UI."""

from __future__ import annotations

AUTHORIZE_PATH = "/oauth/authorize"
TOKEN_PATH = "/oauth/token"
REGISTER_PATH = "/oauth/register"
REVOKE_PATH = "/oauth/revoke"
OAUTH_PATHS = (AUTHORIZE_PATH, TOKEN_PATH, REGISTER_PATH, REVOKE_PATH)
# The web UI's page where the person answers a sign-in, or reads why it could not start.
CONSENT_PAGE_PATH = "/oauth/consent"
# The metadata documents: the authorization server's (RFC 8414), and /mcp's as a protected resource (RFC 9728), also
# at the bare path for clients that look there.
AUTHORIZATION_SERVER_METADATA_PATH = "/.well-known/oauth-authorization-server"
RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource/mcp"
RESOURCE_METADATA_ROOT_PATH = "/.well-known/oauth-protected-resource"

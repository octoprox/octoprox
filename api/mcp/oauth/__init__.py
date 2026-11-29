# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""App sign-in's MCP library adapters: Octoprox as its own OAuth server beside ``/mcp``, never inside its MCP server.

``clients`` holds the apps as the library's clients, ``provider`` the library's authorization server provider over
``api.oauth``, and ``routes`` the ``/oauth/*`` and ``/.well-known/*`` endpoints with the metadata they serve.
"""

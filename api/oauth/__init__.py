# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""App sign-in for AI apps, the parts that need no MCP SDK.

``paths`` names app sign-in's endpoints and pages, which the ``/mcp`` router, the web UI's catch-all and the SDK
adapters in ``api.mcp.oauth`` share. ``consent`` parks a sign-in for the person's answer and hands the app a one-time
code; ``grants`` turns the code into an app connection and rotates its refresh token; ``documents`` reads the client
documents apps identify with. Each owns its constants: the consent cookie and the lifetimes.
"""

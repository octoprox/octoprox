# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""AI assistant access at ``/mcp`` on api and all processes, whose tools call the api's services as the caller.

The only package that imports the MCP library, imported by ``api.routes.mcp`` only while ``OCTOPROX_MCP_ENABLED`` is
on, so no other role, and no install that turned it off, loads the library.
"""

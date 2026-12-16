# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""octoprox_targets: where a project's requests can go, and the proxy username that asks for it."""

from __future__ import annotations

from api.mcp.context import Caller
from api.mcp.tools.spec import ToolSpec
from api.models import mcp_catalogue
from api.models.connect import ConnectInfo
from api.models.mcp import CityName, CountryCode, ProjectRef, RequestTag, SessionId, StateCode


async def octoprox_targets(
    caller: Caller,
    project: ProjectRef,
    country: CountryCode | None = None,
    state: StateCode | None = None,
    city: CityName | None = None,
    session: SessionId | None = None,
    tag: RequestTag | None = None,
) -> ConnectInfo:
    """The proxy and SOCKS5 endpoints, the username for the place, session and tag, where it would route, and the
    places served."""
    runtime = caller.process.runtime
    project_id = (await runtime.runtime_view.find_project(project)).id
    info = await runtime.connect_service.info(project_id, country, state, city, session, tag=tag)
    return info.narrowed().hosted_at(caller.process.settings.public_url)


TARGETS = ToolSpec(
    mcp_catalogue.TARGETS,
    octoprox_targets,
    description=(
        "Where a project's requests can go and how to ask for it: the proxy endpoint, the countries served, the "
        "states and cities of the asked country, and the username for a country, state, city, session and tag, read "
        "as the proxy reads it, with the refusal it would give and the connectors it would route to now. A client "
        "connects to scheme://<username>:<project password>@host:port; the password is never shown, so ask the user "
        "for it. socks, when set, is where SOCKS5 clients connect (socks5h://, the same credentials); HTTP/3 goes "
        "over its UDP ASSOCIATE through the routes marked udp. A route marked dynamic gets a fresh exit per request "
        "unless a session keeps it."
    ),
    timeout_seconds=15,
)

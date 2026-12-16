# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""What the Connect page shows: how a client reaches a project's proxy, and what the proxy makes of a username."""

from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel


class ConnectEndpoint(BaseModel):
    """Where clients reach the proxy listener."""

    # https when a load balancer terminates TLS in front of the listener.
    scheme: Literal["http", "https"]
    # None when no public host is configured: the web UI uses the host it was reached at, and MCP the public URL's.
    host: str | None
    # None when the public URL names no port: clients use the scheme's default, and URLs leave it out.
    port: int | None


class ConnectSocksEndpoint(BaseModel):
    """Where SOCKS5 clients reach the proxy listener, HTTP/3 over UDP ASSOCIATE included."""

    # None when no address is configured, as for the HTTP endpoint.
    host: str | None
    port: int


class ConnectLocation(BaseModel):
    """The place a username asks for, normalised as the proxy reads it."""

    country: str | None
    state: str | None
    city: str | None


class ConnectRoute(BaseModel):
    """One connector a request with the username would reach now."""

    connector_id: str
    connector_name: str
    # A dynamic-sessions gateway: the place is rendered into a fresh vendor session per request.
    dynamic: bool
    # Nothing serves the country yet: this "All countries" pool provisions a slot group for it on the first request.
    on_demand: bool
    # It takes HTTP/3: SOCKS5 UDP associations go through it (``ConnectorView.takes_udp``).
    udp: bool
    # Routable proxies of the connector for the username (the gateway row for a dynamic connector).
    proxies: int
    # Expected share of requests by routing weight, among the connectors listed.
    share: float


class ConnectPlace(BaseModel):
    """A state or city some of the project's fixed exits are known to be in."""

    country: str
    state: str | None
    city: str | None
    proxies: int


class ConnectInfo(BaseModel):
    """The proxy and SOCKS5 endpoints, the username for the place and session asked for, and where it would route."""

    endpoint: ConnectEndpoint
    # None behind an https endpoint with no SOCKS5 address set, since a balancer that terminates TLS carries none.
    socks: ConnectSocksEndpoint | None
    # The username to send: canonical when it parses, as composed when it does not.
    username: str
    sessid: str | None
    location: ConnectLocation | None
    # Why the proxy would refuse the username (its 400 message), or None.
    error: str | None
    routes: list[ConnectRoute]
    # Countries the project serves now: declared by a connector or the known country of a healthy exit.
    countries: list[str]
    # A country outside ``countries`` is served too (a dynamic gateway or pool with no country list).
    any_country: bool
    places: list[ConnectPlace]

    def narrowed(self) -> "ConnectInfo":
        """This answer with the places of the country the username asks for alone; none when it asks for no country."""
        country = self.location.country if self.location else None
        return self.model_copy(update={"places": [place for place in self.places if country and place.country == country]})

    def hosted_at(self, public_url: str) -> "ConnectInfo":
        """This answer with a missing proxy or SOCKS5 host taken from the public URL's host name, as the Connect page
        takes the browser's; the scheme and ports stay the proxy's, and an unset public URL leaves the hosts null."""
        host = urlsplit(public_url).hostname
        if not host:
            return self
        update: dict[str, BaseModel] = {}
        if self.endpoint.host is None:
            update["endpoint"] = self.endpoint.model_copy(update={"host": host})
        if self.socks is not None and self.socks.host is None:
            update["socks"] = self.socks.model_copy(update={"host": host})
        return self.model_copy(update=update)

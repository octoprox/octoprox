---
layout: docs
title: "Domain Filtering per Connector"
nav_id: domain-filtering
description: "Route only certain target domains through a connector with whitelist or blacklist rules, matched hierarchically across subdomains."
---

# Domain Filtering

<p class="subtitle">Control which target domains are routed through each connector.</p>

Connectors support optional domain-based filtering to control which target domains their proxies serve. This is configured per-connector via the `routing_config` field.

- **Whitelist mode** - Only requests for the listed domains are routed through the connector.
- **Blacklist mode** - All requests *except* those for the listed domains are routed through the connector.

Domain matching is hierarchical: `bing.com` matches `bing.com` and all subdomains (`www.bing.com`, `images.bing.com`, etc.).

Connectors with no domain filtering rules (the default) allow all domains. See the [API Reference]({{ site.baseurl }}/api#domain-filtering-routing_config) for configuration details.

Domain filtering combines with [country routing]({{ site.baseurl }}/routing-strategies#country-routing): a request with a `-cc-<code>` username suffix only considers connectors that both allow the target domain and serve that country.

It also feeds [connector weights]({{ site.baseurl }}/routing-strategies#connector-weights): a connector whose filter excludes the target domain takes no share of that request, and the remaining connectors split it by their own weights.

## HTTP/3 (UDP)

A connector with a whitelist takes no [HTTP/3 associations]({{ site.baseurl }}/connecting#http3-over-socks5-udp): its connector is chosen when the association is set up, before any datagram names a site. Its [HTTP/3 switch]({{ site.baseurl }}/providers#http3-udp) stays as it is and applies again once the whitelist is removed.

A blacklist applies to each QUIC connection in an association, by its site name: the name the client's SOCKS5 UDP header carries, else the one the first packets' TLS handshake asks for. Each connection is judged on its own, also when a client runs several over one UDP socket: the relay tells them apart by the connection ID their handshake packets carry, so a connection to a listed site is refused while one to another site on the same socket goes through, whichever comes first. A connection to a blacklisted site is refused and its datagrams dropped, counted in `octoprox_gateway_udp_dropped_total{reason="domain"}`, while the association and its other connections go on. The refusal is the one a QUIC server sends when it turns a connection away (`CONNECTION_REFUSED`), so an HTTP/3 client gives up at once and retries over TCP, where the domain filter applies as it does to any request, instead of waiting out its handshake timeout. The relay answers up to three of each refused connection's Initial packets, the ones that open its handshake, under the SOCKS5 UDP header the client sent it with, so a client that put the site's name in that header gets the name back there. A connection whose name stays unknown, because its header names an IP and its first packets carry no readable name, is let through. Once a connection's server has answered, its packets are not checked again: a blacklist edit applies to the connections that start after it, as it does to TCP requests, while a datagram whose header names a listed site is dropped whenever it comes. Clients that put the site's name in the header are filtered from the first packet, and every datagram is checked by the name its own header carries, so a client sending to several sites from one socket cannot reach a listed one through it; for the others, the relay holds a connection's first packets for at most 50 ms on a blacklist connector while it reads the name. A connection none of whose datagrams got through never reached the exit, so like a TCP request to a listed host it counts nowhere: not on the Hosts page and not for [exit reputation]({{ site.baseurl }}/exit-reputation).

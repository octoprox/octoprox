---
layout: docs
title: "Connecting Clients"
nav_id: connecting
description: "Point an HTTP or SOCKS5 client at an Octoprox project: the proxy endpoint, the username with its country, state, city and session, HTTP/3 over SOCKS5 UDP, and ready-made examples for curl, Python, Node.js and Playwright."
---

# Connecting Clients

<p class="subtitle">Send requests through a project's proxy, with a country, state, city or sticky session chosen per request.</p>

Every project is one proxy endpoint with its own credentials. A client points its HTTP proxy setting at Octoprox, authenticates with the project's username and password, and adds routing parameters to the username to choose where the request exits. The **Connect** page in each project (under Tools) builds all of this for you: pick a place and a session and it shows the credentials, the proxy URL, whether the project can serve that place right now, and code to copy. An AI agent's browser or fetch tool takes the same proxy URL (see [Use Octoprox as your agent's proxy]({{ site.baseurl }}/mcp#use-octoprox-as-your-agents-proxy)).

## Endpoint

Octoprox speaks plain HTTP on its proxy port (`8080` by default, `server.proxy_port`): HTTP requests are forwarded and HTTPS goes through a `CONNECT` tunnel. Reached directly, the proxy URL starts with `http://`, even when every target is `https://`. The same port also speaks [SOCKS5](#socks5), told apart by the client's first byte, so a SOCKS5 client uses the same host, port and credentials.

A load balancer that terminates TLS in front of the proxy port makes it an **HTTPS proxy**: clients use an `https://` proxy URL, and the connection to the proxy, the `Proxy-Authorization` credentials included, is encrypted. The balancer forwards the decrypted stream to the proxy port unchanged (a TCP or TLS stream listener, not an HTTP one, since `CONNECT` tunnels must pass through). curl, Python requests, undici and Chromium (Playwright) all take `https://` proxy URLs, with or without a port; without one they connect to 443.

| What | Value |
|------|-------|
| Protocol | HTTP, or HTTPS behind a load balancer that terminates TLS; SOCKS5 on the same port, reached directly or through a balancer that passes TCP through as it is |
| Host | The address clients reach Octoprox at, usually the host of the web UI |
| Port | `8080`, or what the load balancer publishes; may be left out for HTTPS on 443 (curl reads a bare `http://` proxy as port 1080, so an HTTP URL names its port) |
| Username | The project's username, plus routing parameters |
| Password | The project's password |

Behind a load balancer or a NAT the proxy is published under another address than the gateway listens on. Set `OCTOPROX_PROXY_PUBLIC_URL` (see [Configuration]({{ site.baseurl }}/configuration#environment-variables)) to the URL clients should use, for example `https://proxy.example.com` or `https://proxy.example.com:8443`: the Connect page and its examples use it as given, leaving the port out when an `https://` URL has none (an `http://` one without a port gets `80`). Without it the page shows `http://` on the host the browser reached the web UI at and the proxy port, and [AI assistants]({{ site.baseurl }}/mcp) get the host of `OCTOPROX_PUBLIC_URL`.

The page also shows a `socks5h://` URL for [SOCKS5](#socks5) clients, which [HTTP/3](#http3-over-socks5-udp) needs: the proxy URL's host and port while that is `http://`. A balancer that terminates TLS carries no SOCKS5, so behind an `https://` proxy URL the page names no SOCKS5 address unless `OCTOPROX_PROXY_SOCKS_URL` gives one that reaches the gateways over plain TCP, such as a Service on the gateways' port 8080 for clients inside a Kubernetes cluster (`socks5h://octoprox-gateway:8080`). Set it also when SOCKS5 clients use another address than HTTP ones; without a port it means `1080`, the SOCKS default.

The Connect page is served by the api, so these settings belong on the api. In a [role cluster]({{ site.baseurl }}/deployment#role-cluster) set `OCTOPROX_PROXY_PUBLIC_URL` whenever clients reach the gateways at another host or port than the one the web UI is reached at, as behind separate load balancers for the UI and the proxy; an api in a cluster without it logs `The Connect page names the web UI's host as the proxy's` when it starts.

## Username parameters

Routing parameters are appended to the project username as `-<key>-<value>` segments, in any order. The password never changes.

| Parameter | Example | Effect |
|-----------|---------|--------|
| `-cc-<country>` | `-cc-us` | Exit in a country (ISO 3166-1 alpha-2, `uk` is accepted for `gb`). See [Country routing]({{ site.baseurl }}/routing-strategies#country-routing) |
| `-st-<state>` | `-st-ny` | Exit in a state, province or other first-level subdivision (ISO 3166-2 code). Needs `-cc-` |
| `-city-<city>` | `-city-new_york` | Exit in a city, as a slug: lower case, underscores for spaces. Needs `-cc-` |
| `-sessid-<id>` | `-sessid-order-42` | Keep the same exit across requests. See [Session IDs]({{ site.baseurl }}/routing-strategies#session-ids) |
| `-prxy-<proxy id>` | `-prxy-3f2a9c1e-5b7d-4e8f-9a0b-1c2d3e4f5a6b` | Go through this proxy of the project and no other; the request fails when it cannot serve it. See [Pinning a proxy]({{ site.baseurl }}/routing-strategies#pinning-a-proxy) |
| `-tag-<id>` | `-tag-job42-7` | No effect on routing: names the request for an [exit report]({{ site.baseurl }}/exit-reputation#reporting-exits), which tells Octoprox a site blocked it: report with the same username within 2 minutes |

```
myuser-cc-us-st-ny-city-new_york-sessid-order-42
```

The Connect page normalises what you type the way the proxy does (`New York`, `new-york` and `nyc` all become `new_york`) and shows the username in that form. A session ID or a tag must not contain one of the reserved delimiters (`-cc-`, `-st-`, `-city-`, `-sessid-`, `-prxy-`, `-tag-`), nor start with one without its first dash (`-sessid-st-ny` reads as `-st-ny`), and must not contain a colon, since Basic auth splits the username from the password at the first colon. Without `-sessid-` each request is routed on its own; with it, the [sticky strategy]({{ site.baseurl }}/routing-strategies#session-ids) keeps the session on one proxy, and a [dynamic-sessions]({{ site.baseurl }}/providers#descriptor-reference) connector keeps one vendor session for it under every strategy, until preflight refuses its exit in a project that [moves refused sessions]({{ site.baseurl }}/location-routing#moving-a-refused-session).

## Examples

The examples fetch [ipinfo.io](https://ipinfo.io/json), which answers with the exit IP and where it is, so the targeting can be seen taking effect. Replace the credentials with your project's.

**curl**

```bash
curl --proxy 'http://proxy.example.com:8080' \
  --proxy-user 'myuser-cc-us-st-ny:mypassword' \
  'https://ipinfo.io/json'
```

**Python** (requests)

```python
import requests

proxy = "http://myuser-cc-us-st-ny:mypassword@proxy.example.com:8080"
proxies = {"http": proxy, "https": proxy}

response = requests.get("https://ipinfo.io/json", proxies=proxies, timeout=30)
print(response.text)
```

**Node.js** (undici)

```javascript
// npm install undici
import { ProxyAgent, fetch } from 'undici'

const dispatcher = new ProxyAgent('http://myuser-cc-us-st-ny:mypassword@proxy.example.com:8080')
const response = await fetch('https://ipinfo.io/json', { dispatcher })
console.log(await response.text())
```

**Playwright** (Python)

```python
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(proxy={
        "server": "http://proxy.example.com:8080",
        "username": "myuser-cc-us-st-ny",
        "password": "mypassword",
    })
    page = browser.new_page()
    page.goto("https://ipinfo.io/json")
    print(page.inner_text("body"))
    browser.close()
```

**Environment variables**

```bash
export https_proxy='http://myuser-cc-us-st-ny:mypassword@proxy.example.com:8080'
export http_proxy="$https_proxy"
curl 'https://ipinfo.io/json'
```

In the URL form the username and password are percent-encoded: a password containing `@`, `:` or `/` would otherwise end the credentials early. The Connect page does this for you; curl's `--proxy-user` and Playwright's separate fields need no encoding. Many scraping tools also import the `host:port:username:password` line the page offers.

### With TLS interception

When the project's [TLS interception]({{ site.baseurl }}/tls-interception) is on, clients must trust the Octoprox CA. Download it from the Connect page (or `GET /api/v1/projects/ca-certificate`) as `octoprox-ca.crt`, then pass `--cacert octoprox-ca.crt` to curl, `verify="octoprox-ca.crt"` to requests, or `requestTls: { ca: readFileSync('octoprox-ca.crt') }` to undici's `ProxyAgent`. The Connect page adds these to its examples when interception is on.

Behind an HTTPS proxy there are two certificates: the load balancer's, which clients check against their usual roots, and the one interception presents for the site, signed by the Octoprox CA. curl (`--cacert` covers the site only), undici (`requestTls` likewise) and Playwright keep them apart. Python requests does not: it checks both against the one `verify` bundle, so `verify="octoprox-ca.crt"` alone fails on the balancer's certificate. Give it a bundle with both:

```bash
cat "$(python -m certifi)" octoprox-ca.crt > octoprox-bundle.pem
```

and pass `verify="octoprox-bundle.pem"` (or set `REQUESTS_CA_BUNDLE` to it). The Connect page's Python example does this when the endpoint is HTTPS.

## SOCKS5

A SOCKS5 client uses the proxy port with the project's username, routing parameters included, and password. The Connect page shows the SOCKS5 URL (see [Endpoint](#endpoint)); reached directly, it is the HTTP proxy URL with another scheme:

```bash
curl --proxy 'socks5h://proxy.example.com:8080' \
  --proxy-user 'myuser-cc-au-sessid-123:mypassword' \
  'https://ipinfo.io/json'
```

In Python, requests takes the same URL once `requests[socks]` is installed: `proxies={"https": "socks5h://myuser-cc-au-sessid-123:mypassword@proxy.example.com:8080"}`.

- **Username and password only** (RFC 1929). A client that offers no username and password is turned away (method `0xFF`), and one whose credentials match no project gets status `1` and is closed, as an HTTP client gets a 407; neither is logged. The greeting, the credentials and the request must arrive within `proxy.connection.timeout_seconds` (30 seconds).
- **CONNECT** carries TCP exactly as an HTTP `CONNECT` does: the same routing, location check, metering, limits and failure log, which records it with method `CONNECT`. The success reply comes once the upstream leg is up.
- **UDP ASSOCIATE** carries HTTP/3; see [HTTP/3 over SOCKS5 UDP](#http3-over-socks5-udp). BIND is not supported (`0x07`).
- **Use `socks5h://`, not `socks5://`.** With `socks5h://` the client sends the site's name, which Octoprox passes on for the vendor to look up near the exit. With `socks5://` the client looks the name up itself and sends only an IP, so [domain filters]({{ site.baseurl }}/domain-filtering), the Hosts page, [exit reputation]({{ site.baseurl }}/exit-reputation) and the Failures page see that IP rather than the site. On a project with [TLS interception]({{ site.baseurl }}/tls-interception), Octoprox gives the interception the name the client's TLS handshake asks for, so an IP target still gets a certificate for the site.
- **No exit headers.** SOCKS5 replies carry no headers, so a SOCKS5 client never gets the [exit headers](#exit-headers). To [report exits]({{ site.baseurl }}/exit-reputation#reporting-exits), name them with `-tag-`.

### SOCKS5 reply codes

A refused SOCKS5 request gets one reply code and no text. The Failures page keeps what an HTTP client would have been told, with the full message, under the same kinds.

| Reply | When |
|-------|------|
| `0x01` general failure | Every proxy that could serve the request is [rate limited]({{ site.baseurl }}/rate-limiting) (an HTTP client's 429), the upstream leg failed another way, the gateway is stopping, or the gateway's UDP relay has no port or socket free or is at its socket cap (`proxy.udp_relay.max_sockets`) |
| `0x02` not allowed by ruleset | A username parameter cannot be read (400), nothing serves the place asked for or the proxy `-prxy-` names (502), every exit is avoided for the site, every connector that could serve it is over its [traffic limit]({{ site.baseurl }}/traffic-limits) (509), the exit failed the [location check]({{ site.baseurl }}/location-routing), or the vendor refused the connector's credentials or answered the tunnel with a 4xx. For UDP ASSOCIATE also: no connector of the project takes UDP (or none of those [reserving]({{ site.baseurl }}/routing-strategies#reserved-and-excluded-countries) the country asked for), the session is held to one that does not, or the project intercepts TLS |
| `0x03` network unreachable | The upstream proxy could not be reached |
| `0x04` host unreachable | The upstream proxy answered the tunnel with a 5xx |
| `0x06` TTL expired | A timeout (an HTTP client's 504): the upstream proxy, the 8-second setup of a UDP association, or its HTTP/3 location check got no answer in time |
| `0x07` command not supported | BIND, a command RFC 1928 does not define, or a UDP ASSOCIATE on a gateway whose UDP relay is off (`proxy.udp_relay.enabled`, off by default) |
| `0x08` address type not supported | An address type other than IPv4, a name or IPv6 |
| The vendor's own code | The upstream proxy is itself SOCKS5 and refused with a code: passed on as it is |

## HTTP/3 over SOCKS5 UDP

HTTP/3 runs over QUIC, on UDP, which no `CONNECT` tunnel carries. A SOCKS5 client gets it through Octoprox with UDP ASSOCIATE: Octoprox relays the client's QUIC packets to the vendor's own SOCKS5 UDP relay unchanged, and the site sees them come from the vendor's exit IP. Octoprox never decrypts them. Sites that do not speak HTTP/3 are still reached over TCP, with `CONNECT`.

It is for clients that reach a gateway directly over UDP with their own address: on the gateways' own network, or at a Docker install's published UDP range, the role cluster's nginx passing each client's address on to the gateways. The relay is off by default and switched on per deployment (see [Reaching the relay](#reaching-the-relay)). Clients cannot use it where a balancer or NAT hides their address from the gateway (a TLS-terminating balancer, or an L4 one that neither keeps it nor sends it in a PROXY protocol version 1 header), or where they cannot send UDP to the address in the reply, such as a pod IP from outside a Kubernetes cluster. Two cautions:

- **Clients that share one public address share each other's associations.** Datagrams are known only by the address they come from, so a client behind the same NAT, or on the same Docker host, can send datagrams into another client's association, billed to that association's project.
- **Some clients send QUIC directly, around the proxy** (reqwest; tls-client before 1.16.0), which exposes the machine's own address to the site. Check that a client sends its HTTP/3 through UDP ASSOCIATE, or turn its HTTP/3 off.

It needs three things:

- **A connector that takes UDP**: one whose provider's YAML declares a UDP relay for its proxy type, which only vendor connectors with sessions can have, with its HTTP/3 (UDP) switch on and no domain whitelist (see [HTTP/3 (UDP)]({{ site.baseurl }}/providers#http3-udp)). Only those connectors take associations; the others go on serving TCP. The Connect page marks them HTTP/3.
- **A project without [TLS interception]({{ site.baseurl }}/tls-interception)**, whose rules cannot see inside QUIC.
- **A client that reaches the gateway's relay address** with its own address (see [Reaching the relay](#reaching-the-relay)).

### What a client sends

1. A TCP connection to the proxy port, with the SOCKS5 greeting and the same username and password as its TCP requests: the same `-sessid-` and place, so both reach the same vendor session (see [One exit for TCP and UDP](#one-exit-for-tcp-and-udp)).
2. A UDP ASSOCIATE request with `0.0.0.0:0` as its destination, so its datagrams may come from any source port of the address it connected from, or with the one source port they will come from.
3. The reply names the address and UDP port to send datagrams to. It comes once Octoprox has chosen the connector, checked the exit where the project asks for it and opened the vendor's relay, within 8 seconds; allow at least 10 for the connection, the greeting and the reply.
4. Each datagram carries the SOCKS5 UDP header (RFC 1928, section 7) with RSV and FRAG zero (no fragmentation) and destination port 443, then the QUIC packet. Answers come back from the same address and port, each with the header the vendor's relay put on it, which names the address the answer came from even when the datagram named the site.
5. The association lasts as long as the TCP connection of step 1 stays open. Close it to end the association. When Octoprox ends it, that connection closes: watch it, and associate again for more HTTP/3.

Each source port of the client is one QUIC connection, named once by its first datagrams: a client that sends to several sites from one socket has all of that socket's traffic counted under the first site that reached the exit. An association carries up to 16 at a time: a new one takes the place of the one idle longest once that has carried nothing for 5 seconds, and is dropped while all 16 are busier; one that carried nothing for 2 minutes is closed. Each has a vendor association of its own, all in the association's one vendor session, so a source port gets only its own answers however many the client runs at once. The first source port uses the vendor association opened before the reply, unless the location check ran over HTTP/3 through it; the first datagrams from any other wait while its own opens, typically a TCP connection and three round trips to the vendor's SOCKS5 port. Datagrams are dropped without an answer, and counted in `octoprox_gateway_udp_dropped_total` (see [Metrics]({{ site.baseurl }}/metrics#the-udp-relay)), when they come from another IP than the TCP connection's (or another source port than the one it named), have RSV or FRAG set, an unknown address type or a short header, are for a port other than 443, find the way out full, would open a new QUIC connection without room under the gateway relay's socket cap or while 16 others in the association are busy, come while 16 datagrams already wait for their site name's lookup, or wait for their source port's vendor association while 16 already do, or when the vendor refuses it or takes more than 3 seconds (QUIC sends them again). Only answers from port 443 come back: any other answer from the vendor's relay, such as a late answer to a site name lookup, is dropped the same way.

**Send site names in the header.** Put the site's name in each datagram's header (address type 3), as `socks5h://` does for TCP, rather than an address the client looked up. Octoprox looks the name up once per association (it keeps the 256 names used most recently) at a public resolver (1.1.1.1), asking through the vendor association of the source port that sent it so the answer is the one near the exit, and sends every datagram for that name to the one address it gave. That reaches the site's server nearest the exit; a name looked up by the client gets the server nearest to the client, which can be on another continent from the exit and cost every round trip. It also keeps each QUIC connection on one server: some vendors look a name up again for every datagram, which spreads a connection over a site's several servers and breaks its handshake. The first datagrams for a name wait for the lookup, typically a few hundred milliseconds. Without a usable answer within 1.5 seconds, its datagrams go by name for the rest of the association, for the vendor to look up. Octoprox also knows the site at once, so the Hosts page and exit reputation count the connection under its name, and a domain blacklist applies to it without delay; a name the blacklist lists is never looked up. For a connection whose header names an address, Octoprox reads the name from its first QUIC packets: the server name the client's TLS handshake asks for, which any observer on the path can read. The QUIC packets themselves are never altered or decrypted.

### One exit for TCP and UDP

An association uses the vendor session its username renders, the same one the session's TCP requests use, so with a vendor that gives one session the same exit on its HTTP and SOCKS5 ports the site sees one IP for both. This holds under the [sticky strategy]({{ site.baseurl }}/routing-strategies#session-ids), with [`-prxy-` pinning]({{ site.baseurl }}/routing-strategies#pinning-a-proxy), or in a project with one connector; the other strategies may send one session's TCP requests to several connectors anyway.

- A session held to a connector that takes no UDP is refused (`0x02`) rather than moved, so its TCP exit never changes: it stays on HTTP/2 over TCP. A session with no proxy yet is placed on a connector that takes UDP, and its later TCP requests follow it.
- A live association keeps its session's sticky binding in use, so a session that moved to HTTP/3 keeps its proxy for its next TCP request.
- When the session's TCP exit moves while an association is live (a project that [moves refused sessions]({{ site.baseurl }}/location-routing#moving-a-refused-session), or the vendor ending its session), the association stays on its vendor session until the client associates again.
- An association without `-sessid-` gets a vendor session of its own.

### What applies to an association

- The username parameters, routing, [location check]({{ site.baseurl }}/location-routing#udp-associations-http3), [traffic limits]({{ site.baseurl }}/traffic-limits) and [rate limits]({{ site.baseurl }}/rate-limiting) apply as for a TCP request, and `-tag-` notes its exit for [exit reports]({{ site.baseurl }}/exit-reputation#reporting-exits).
- It counts as one request, its latency its setup time, and its bytes are the QUIC bytes past each datagram's header. Each QUIC connection is counted on the Hosts page under its site (see [Metrics]({{ site.baseurl }}/metrics#udp-associations-http3)).
- A refusal is answered with a [reply code](#socks5-reply-codes) and logged on the Failures page with method `UDP ASSOCIATE` and target `udp`, unless it was refused by design, the gateway had no relay port or socket free or was at its relay socket cap, or the gateway's relay is off. By design means the project has no connector that takes UDP (or none of those reserving the country asked for), the session is held to one that does not, or the project intercepts TLS; those are counted only in `octoprox_gateway_udp_associate_refused_total`, so a project whose sessions mostly stay on TCP shows no standing warning.
- No exit headers, and [exit reputation]({{ site.baseurl }}/exit-reputation#routing) does not choose an association's connector, since no site is known yet when it is chosen.

The association ends when the client closes its TCP connection, when the vendor closes its own, when its connector's traffic limit with the `interrupt` action is reached or the connector stops taking UDP (its HTTP/3 switch turned off, the `udp` block removed from its provider's YAML, or a domain whitelist added: within about 5 seconds), or when the gateway stops, as on every restart or deploy. The client sees its TCP connection close.

### Reaching the relay

The reply names the address the client's TCP connection reached, which on Kubernetes is the gateway pod's own IP, and a port the kernel picks, unless the install sets `proxy.udp_relay.advertise_host` and `proxy.udp_relay.port_range` (see [Configuration]({{ site.baseurl }}/configuration#proxy-configuration)), as Docker installs do. So:

- The client must be able to send UDP to that address and port: on Kubernetes, straight to the gateway pod (see [Running on Kubernetes]({{ site.baseurl }}/kubernetes#http3-through-the-proxy)); on Docker, to the published range (see [Deployment]({{ site.baseurl }}/deployment#http3-through-the-proxy)).
- Its TCP connection must reach the gateway with the client's own address, since datagrams are taken only from it. A balancer in front of the proxy port that replaces the address (a cloud balancer without client IP preservation) makes every datagram fail that check, unless it sends the address in a PROXY protocol version 1 header to gateways with `proxy.proxy_protocol.enabled` on, as the bundled cluster's nginx does (see [Configuration]({{ site.baseurl }}/configuration#proxy-configuration)). The relay is off by default (`proxy.udp_relay.enabled`), and a gateway with it off answers `0x07` at once, so its clients use TCP rather than wait on HTTP/3; leave it off where clients reach Octoprox only through a balancer that does neither.

## Where a username goes

Below the credentials the Connect page lists the connectors a request with the username would reach right now and each one's expected share by [weight]({{ site.baseurl }}/routing-strategies#connector-weights). It uses the same eligibility as a real request, so it shows, for example, that a city is served only by a dynamic-sessions connector whose vendor can name it and by fixed exits known to be there, or that an "All countries" pool would create sessions for a new country on the first request. A connector with a [domain filter]({{ site.baseurl }}/domain-filtering) is listed as well, since the page does not know the destination. In a project that does not intercept TLS, connectors that take [HTTP/3](#http3-over-socks5-udp) are marked HTTP/3. The same answer is available from the API: [`GET /api/v1/projects/{project_id}/connect`]({{ site.baseurl }}/api#connect).

## Exit headers

With **Exit headers** on (the project's Location tab, `exit_headers` in the [API]({{ site.baseurl }}/api#projects)), Octoprox tells the client which exit IP served each request, for example to build your own IP database from what the sites you visit report, or to watch exits per connector. It is off by default, so a project's clients see no exit IPs unless the project asks for them.

| Header | Value |
|--------|-------|
| `X-Octoprox-Proxy-Id` | The proxy row the request went through, the same id the Proxies page, the [observation log]({{ site.baseurl }}/ip-attribution) and the API use. Always sent |
| `X-Octoprox-Connector-Id` | The connector that proxy belongs to, for counting requests per connector. It is the id under Details when you open the connector on the Connectors page, with a button that copies it, and the `id` in [`GET /api/v1/projects/{project_id}/connectors`]({{ site.baseurl }}/api#list-connectors). Always sent |
| `X-Octoprox-Exit-Ip` | The exit IP, when Octoprox knows it |
| `X-Octoprox-Exit-Source` | Where the IP came from, below |
| `X-Octoprox-Exit-Checked-At` | When that IP was seen, in UTC (`2026-10-27T09:30:05Z`); left out when nothing recorded it |

An HTTPS request gets them on the `200 Connection Established` that answers its `CONNECT`, which only the client reads: the site never sees them. A plain `http://` request gets them on the response, and any `X-Octoprox-*` header the upstream sent is dropped first, so the ones the client reads are always Octoprox's. A request Octoprox answers with an error, a preflight refusal included, gets none, and neither does traffic from [WireGuard]({{ site.baseurl }}/wireguard) or [OpenVPN]({{ site.baseurl }}/openvpn) devices, which has no proxy answer to carry them, or from a [SOCKS5](#socks5) client, whose replies carry no headers.

| `X-Octoprox-Exit-Source` | Meaning |
|--------------------------|---------|
| `preflight` | The [preflight check]({{ site.baseurl }}/ip-attribution#preflight) echoed this request's exit just before forwarding it |
| `cached` | An earlier echo on the same session, reused for up to `preflight_session_ttl_seconds` (600 by default), or the vendor's session length when that is shorter, and dropped early when a health check sees the exit move. The vendor may still have moved the session in between |
| `last-seen` | No echo answered for the request (preflight off or not needed, or its echo failed), so this is the row's last recorded exit, from discovery, a health check or an earlier preflight. The check time is when Octoprox recorded that exit: a later sighting of the same IP does not move it |

When no IP is known, only the proxy and connector ids are sent. A dynamic-sessions connector picks its exit per request, so its exit is known only when preflight echoed that request: preflight has to be on, and a request without `-sessid-` and without a place that could be refused is echoed only for the connector's `exit_sample_percent` of requests. A row no sighting has placed yet has no IP either.

The headers also name a request's exit in an [exit report]({{ site.baseurl }}/exit-reputation#reporting-exits): `X-Octoprox-Connector-Id` alone for a dynamic connector, with `X-Octoprox-Exit-Ip` for one with IPs.

Most HTTP libraries do not pass the headers of a successful `CONNECT` on to the caller. curl shows them with `-i` or `-D` (unless `--suppress-connect-headers` is given), Go through `http.Transport.OnProxyConnectResponse`, and Python's `http.client` through `HTTPConnection.get_proxy_response_headers()` (Python 3.12 and later). Python requests, httpx, aiohttp and browsers, Playwright included, do not, so with them the headers can only be read on plain `http://` requests.

```bash
curl --proxy 'http://proxy.example.com:8080' \
  --proxy-user 'myuser-cc-us-sessid-a1:mypassword' \
  -s -o /dev/null -D - 'https://ipinfo.io/json' | grep -i '^x-octoprox-'
```

## Troubleshooting

| Response | Meaning |
|----------|---------|
| `407 Proxy Authentication Required` | No credentials, or the username (without its parameters) and password match no project |
| `400 Bad Request` | A parameter cannot be read: a country that is not a two-letter code, a state or city without `-cc-`. The body says which |
| `502 Bad Gateway` | Nothing in the project serves the place asked for, or the exit failed the [preflight check]({{ site.baseurl }}/location-routing). A request is never widened to the country. `Every eligible exit is avoided for <site>`: [exit reputation]({{ site.baseurl }}/exit-reputation#routing) keeps the IP of every row that could serve it away from its site. `Exit <ip> of this session is avoided for <site>`: a `sticky` session's row is, and the project does not move refused sessions. With `-prxy-`, the pinned proxy cannot serve it (`Proxy <id> is not available for ...`): the id is unknown, or the proxy is unhealthy or does not serve the place or destination. Also the upstream proxy could not be reached or refused the tunnel: a vendor's own status, 429 or 407 included, is answered as a 502, since it describes one connector rather than the project and a retry may go through another. A plain `http://` request through an HTTP upstream is not tunnelled, so it gets the vendor's answer as the vendor sent it |
| `504 Gateway Timeout` | The upstream proxy did not answer in time, or the client stopped sending its request body |
| `509 Bandwidth Limit Exceeded` | Every connector that could serve the request is over its [traffic limit]({{ site.baseurl }}/traffic-limits); the status is the connector's `limit_status`, 509 by default |
| `429 Too Many Requests` | Every proxy that could serve the request is [rate limited]({{ site.baseurl }}/rate-limiting), or the one `-prxy-` names is |
| `501 Not Implemented` | The request is CONNECT-UDP (a GET with `Upgrade: connect-udp`), which Octoprox does not carry; nothing reached a vendor. HTTP/3 goes through [SOCKS5 UDP](#http3-over-socks5-udp) |

Most clients drop the body of a failed `CONNECT` and show only the status line, so the explanation is in the reason phrase as well: requests reports `Tunnel connection failed: 502 Bad Gateway (Upstream proxy refused the tunnel: 429 Too Many Requests)`, httpx and aiohttp the same status line. curl prints only the status code; `curl -v` shows the whole line. A failure on the upstream leg, a request refused because its exits are avoided for its site, and a CONNECT-UDP request also carry an [RFC 9209](https://www.rfc-editor.org/rfc/rfc9209) `Proxy-Status` header for clients that read the headers of a failed `CONNECT` (aiohttp's `ClientHttpProxyError.headers`):

| `Proxy-Status` | Meaning |
|----------------|---------|
| `octoprox; error=connection_refused; received-status=429` | The upstream proxy refused the tunnel. `received-status` is its HTTP status, absent for a SOCKS upstream |
| `octoprox; error=destination_unavailable` | The upstream proxy could not be reached |
| `octoprox; error=connection_timeout` | The upstream proxy did not answer in time (with a 504) |
| `octoprox; error=http_protocol_error` | The upstream leg failed another way, for example a reset mid-handshake |
| `octoprox; error=exits_avoided; details="google.com"` | Every exit that could serve the request, or the session's, is avoided for the site named, by [exit reputation]({{ site.baseurl }}/exit-reputation#routing) (with a 502) |
| `octoprox; error=http_request_denied; details="CONNECT-UDP is not supported"` | A CONNECT-UDP request, refused without asking a vendor (with a 501) |

A SOCKS5 client gets a reply code instead of a status, reason phrase or `Proxy-Status` (see [SOCKS5 reply codes](#socks5-reply-codes)); the Failures page shows the full message. An HTTP/3 client whose association works but whose site never answers should check that its datagrams reach the relay address in the reply from the address its TCP connection came from (see [Reaching the relay](#reaching-the-relay)), and `octoprox_gateway_udp_dropped_total` for the reason any were dropped.

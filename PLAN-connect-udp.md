# CONNECT-UDP (RFC 9298) on the proxy port - plan

Status: draft for later. Not approved, nothing built. Written 2026-12-14 after Ivan decided to keep SOCKS5 UDP for clients that reach a gateway directly and to add CONNECT-UDP later from a plan. Phase 1 is built only when its trigger fires (When to build). Facts from the two research rounds are stated as those rounds verified them (read in source or run); *unverified* marks what nobody ran or read. Revised the same day after a critique, with the 7.1.0 build's names and its curl_cffi run.

## Goal

Give HTTP/3 to clients that cannot send UDP to a gateway: internet clients behind NAT, CGNAT or a firewall that blocks UDP, and clients behind a balancer that hides their address or spreads UDP over pods. CONNECT-UDP (RFC 9298, with the Capsule Protocol of RFC 9297, tightened by RFC 9931) carries the client's QUIC packets inside its logged-in TCP connection to 8080. No UDP reaches the gateway and no client address is trusted. The vendor side stays as built: the gateway turns each capsule into a SOCKS5 UDP datagram to the vendor's relay.

It sits alongside SOCKS5 UDP ASSOCIATE and replaces none of it. SOCKS5 UDP keeps serving direct-reach clients and the clients that speak only SOCKS5 (some Go HTTP/3 clients, anti-detect browsers, tun2socks). Most clients (Chromium automation, requests, httpx, Go net/http and the rest) send no HTTP/3 through any proxy and keep HTTP/2 over CONNECT whatever is built.

**Phase 1:** RFC 9298 over HTTP/1.1 Upgrade on the existing proxy port. It is one more request on TCP 8080, so it passes unchanged through L4 balancers, nginx's stream proxy, ClusterIP and Docker's published ports, with no port range, advertise address or PROXY protocol; a TLS-terminating front passes it only if it terminates at layer 4 and offers HTTP/1.1 alone (Open decision 8). Its clients today: curl_cffi 0.17+, which documents CONNECT-UDP for `https://` proxies only (0.17.1 is the latest, checked 2026-12-14). The 7.1.0 build's run (curl_cffi 0.17.1 against the real listener, a fake vendor behind it) saw it send the request through an `http://` proxy too, but nothing answered with a 101, so whether it carries datagrams through an `http://` proxy is *unverified* (step 0). Then curl-impersonate 2.3+ (its HTTP/1.1 fix merged the day 2.3.0 shipped; that 2.3.0 carries it is *unverified*), curl 8.21+ built with HTTP/3 proxy support (experimental; whether default HTTP/3 builds send it is *unverified*), and custom QUIC code (a 135-line quic-go packet connection worked in the research probe).

**Phase 2:** CONNECT-UDP over HTTP/3 for standard MASQUE clients, outlined at the end and not planned in detail.

What changes for whom in phase 1:
- **Operators:** one switch per deployment, off by default (Open decision 2). No ports, ranges or firewall rules. Whether a TLS front is needed follows step 0's `http://` result (Open decision 8).
- **Clients:** with the switch on, a CONNECT-UDP request to an allowed site gets a 101 and carries HTTP/3; a refusal is an HTTP status with Proxy-Status. With it off, the 501 that 7.1.0 answers.
- **SOCKS5 UDP users:** nothing changes (Rollout).

## When to build

Phase 1 starts when either of these happens:
- The 7.1.0 counter, `octoprox_gateway_connect_udp_refused_total`, shows real demand on a production install, from a client that is not a test; the threshold is Open decision 10. What it counts follows from the 7.1.0 build's run: after the 501, curl_cffi 0.17.1 with `http_version` v3 fell back to TCP `CONNECT` at once, and with v3only failed (`CONNECT-UDP tunnel failed, response 501`). So v3 users give a steady count and no complaint, v3only users a short burst and then a change of settings. That run used a fake vendor and, for `https://`, an HTTP/1.1-only TLS front. Self-hosted installs report nothing to Ivan, so their demand can only arrive the second way.
- An external user asks for HTTP/3 from outside the network (an issue, a support question).

Phase 2's trigger is under Phase 2.

## Decisions so far

- Ivan, 2026-12-14: keep SOCKS5 UDP, offered to clients that reach a gateway directly over UDP with their own address (same cluster through a ClusterIP Service, same VPC with routable pod IPs, a LAN, the bundled cluster behind nginx with PROXY protocol v1). Built in 7.1.0 with it: the relay off by default in code; CONNECT-UDP requests answered 501 with Proxy-Status and counted (`is_connect_udp` and `_refuse_connect_udp` in `proxy_server.py`; `octoprox_gateway_connect_udp_refused_total`, from `GatewaySnapshot.connect_udp_refused`); a per-gateway cap counted in the relay's UDP sockets (`proxy.udp_relay.max_sockets`, `OCTOPROX_UDP_RELAY_MAX_SOCKETS`, default 12,000; an ASSOCIATE is taken only with two sockets left); docs presenting HTTP/3 for direct-reach clients. This plan's handler replaces that 501 branch when its switch is on.
- Accepted with it: a blacklist edit applies only to new HTTP/3 connections; PROXY protocol stays v1 only.
- Not decided, and a departure: the decision note recommends planning CONNECT-UDP over HTTP/3 (phase 2 here) and considering the HTTP/1.1 variant only if internet clients behind UDP-blocking networks ask. This plan details HTTP/1.1 first and outlines HTTP/3. The reason: HTTP/1.1 is what reaches clients that cannot send UDP to a gateway, the gap SOCKS5 UDP leaves, while HTTP/3 needs the same UDP reach as SOCKS5 UDP and adds clients only once standard MASQUE clients matter. The judge called the HTTP/1.1 variant premature and said it adds little beyond plain curl. Open decision 9.

## How it works

A "flow" below is one CONNECT-UDP request from its 101 to its end: the client's TCP connection, one vendor association and one upstream UDP socket.

```
client --TCP--> gateway:8080  GET /.well-known/masque/udp/www.google.com/443/ HTTP/1.1
                              Host, Connection: Upgrade, Upgrade: connect-udp, Capsule-Protocol: ?1, Proxy-Authorization
       gateway: parse, authenticate, route with the target (UDP connectors, domain filter, exit reputation),
                location check, vendor association in the row's vendor session, then
       gateway -> client: HTTP/1.1 101, Upgrade: connect-udp, Capsule-Protocol: ?1, X-Octoprox-* lines
data:  client --[capsule 00 len | ctx 0 | QUIC]--> gateway --UDP [SOCKS5 hdr www.google.com:443 | QUIC]--> vendor relay --> site
       site --> vendor relay --UDP [hdr | QUIC]--> gateway --[capsule 00 len | ctx 0 | QUIC]--> client
```

### The request

Dispatch stays in `_handle_client`, in the 7.1.0 branch ahead of `_handle_http`: `is_connect_udp(method, headers)` (a GET whose Upgrade lists `connect-udp`; a GET for a `/.well-known/masque/udp/` path without it is forwarded as an ordinary request), today followed by `_refuse_connect_udp`, after authentication and before routing. Today's order holds: request line, headers, Proxy-Authorization (407), then the checks below. Any failure is a 400 and the connection closes. Strict, per RFC 9298 section 3.2, RFC 9297 section 3.2 and RFC 9931:
- Method `GET`, version `HTTP/1.1`.
- Exactly one `Upgrade`, whose value is the one token `connect-udp` (case-insensitive); `Connection` lists `upgrade`; exactly one `Host` with a valid value (RFC 9112 section 3.2 asks a 400 otherwise), not otherwise used. Header order is not checked (curl had a report in Nov 2026 of a strict server refusing its order).
- No `Content-Length`, `Transfer-Encoding` or `Content-Type` (RFC 9297: the Capsule Protocol MUST NOT be used with them), so there is no request body. `Capsule-Protocol` may be absent. Parsed as a Structured Field Item: a Boolean true counts whatever its parameters (`?1;x=1` is true, since receivers MUST ignore unknown parameters), and `?0`, a non-Boolean or a duplicate counts as absent (RFC 9297 section 3.4).
- The head is read keeping duplicates and refusing a line without a colon or a folded line. Today's `_read_headers` keeps the last duplicate and skips such lines: fine for forwarded requests, not for this one. It runs for every request before `is_connect_udp` can tell what the request is, so it also keeps the raw header lines beside the dict it returns (forwarded requests unchanged), and the CONNECT-UDP parser reads those lines strictly (Changes by file).
- The target: origin form `/.well-known/masque/udp/{host}/{port}/` (the Go probe) or absolute form `http(s)://<authority>/.well-known/masque/udp/{host}/{port}/` (curl; RFC 9112 makes servers accept it). The authority is ignored, since behind a balancer it is the balancer's name. The trailing slash is required; a query or fragment is refused. Only the default template is served (RFC 9298 section 2: deployments SHOULD offer it).
- `{host}` is percent-decoded once (a `%` must start two hex digits), then must be an IPv4 literal, an IPv6 literal (colons arrive as `%3A`; brackets and zone IDs refused, per the RFC's ABNF), or a hostname `clean_hostname` accepts, at most 255 bytes so it fits a SOCKS5 name field.
- `{port}` is 1 to 5 digits, 1-65535, then 443 only (Open decision 4).
- RFC 9931: clients MUST NOT send capsules before the 101 on HTTP/1.x. The gateway reads nothing between the head and its answer. A refusal closes the connection, as every refusal on 8080 does today, so early bytes are never read as HTTP. After a 101, bytes already buffered are read as capsules: nothing after it is HTTP.
- Authentication as today: `Proxy-Authorization: Basic` with the username routing parameters (`-cc-`, `-st-`, `-city-`, `-sessid-`, `-prxy-`, `-tag-`). RFC 9298 defines no authentication; curl and sing-box send Proxy-Authorization, so this is a convention.

### Refusals

The failure log keeps method `CONNECT-UDP` and target `host:port`, so these fold apart from CONNECT and `UDP ASSOCIATE` on the Failures page with no new column.

| Situation | Status | Proxy-Status error | Failure log |
|---|---|---|---|
| Switch off | 501, as 7.1.0 | as 7.1.0 | no; the 7.1.0 counter |
| Malformed (rules above) | 400 | - | no |
| No or bad credentials | 407 | - | no |
| Port other than 443 | 403 | `http_request_denied` | no; counted `port` |
| IP literal that is not global unicast (loopback, private, link-local, multicast, broadcast) | 502 | `destination_ip_prohibited` | no; counted `address` |
| Intercepting project; no connector takes UDP; session held to one that does not | 403 | `http_request_denied`, details naming the reason | no; counted by reason, as for ASSOCIATE |
| Gateway at its UDP socket cap | 503 | `connection_limit_reached` | no; counted `cap`, warned as the relay warns |
| No proxy for the site (blacklist, whitelist) or the place asked for | 502, as CONNECT (`NO_PROXY_AVAILABLE`) | as today | yes |
| Every proxy that could serve it quarantined | 429 | as today | yes, `ALL_PROXIES_QUARANTINED` |
| Every connector that could serve it over its traffic limit | the connector's configured status, 509 by default | yes, as today | yes, `TRAFFIC_LIMIT_EXCEEDED` |
| Every exit avoided for the site | 502 | yes, naming the site, as today | yes, `EXITS_AVOIDED` |
| `-st-`/`-city-` without `-cc-` | 400 | - | yes, INVALID_LOCATION |
| Location mismatch, vendor timeout, unreachable or refused, setup deadline | as for ASSOCIATE: 502 or 504 | as today | yes |

Statuses follow RFC 9209's recommendation for each error type. A blocked site gets CONNECT's 502 "No upstream proxy available for ..." (Open decision 6). The 403s are new: the listener answers 403 nowhere today.

### Routing with the target known

- `select_proxy_for_project(..., target_host, ..., udp=True)`: `_takes` already checks the connector's domain filter against the target and its HTTP/3 switch, so blacklists, whitelists and exit reputation (`avoided_site`) work as for CONNECT.
- Whitelist connectors: `ConnectorView.takes_udp` leaves them out today because an ASSOCIATE routes before any site is known. A known target lets them in: the view keeps `udp_capable` (a `udp` block on a proxy type of sessions, with the HTTP/3 switch on), and the no-whitelist rule applies only where no target is known: an ASSOCIATE's routing and its by-design checks. For a flow, `has_udp_connector` and `held_without_udp` count whitelist connectors as taking UDP. Two more callers read `view.takes_udp` and take the flow rule too: `Router.udp_endpoint`, which raises `ValueError` unless it is true, so a whitelist flow would fail as it opens its vendor association; and `Router.takes_udp(connector_id)`, which a running association calls at each flush, so a whitelist flow would end at its first flush. A whitelist edit applies only to new flows, as the accepted rule says of blacklist edits: the flush check asks `udp_capable`, not the whitelist.
- A session held to a connector without UDP is refused, never moved, as for ASSOCIATE.
- **Names (Open decision 3).** The name goes to the vendor in the SOCKS5 header (ATYP 3) and the gateway never resolves it, as for its TCP CONNECTs: the vendor resolves near the exit (Plainproxies does, checked 2026-12-11), and a gateway's own DNS may be split-horizon. This departs from RFC 9298 section 3.1, which says the proxy MUST resolve a name before replying; that rule is written for the host that opens the UDP socket to the target, which here is the vendor. The cost: a name the exit cannot resolve gets a 101 and then a QUIC timeout. IP literals go as ATYP 1 or 4; name rules see only the IP, as for a CONNECT to an IP, and no QUIC handshake is read (Open decision 11: SOCKS5 UDP reads the ClientHello name for an IP, so without it a client could pick IP literals to get past a domain blacklist, and the Hosts page would show IPs).

### Location check and vendor association

The association's setup, generalized once out of `_serve_association` and shared: the 8 s setup deadline; the HTTP/3 echo through the vendor association while the echo advertises `h3`, else the TCP echo before it; one attempt, no session move; verdicts cached per vendor session under the `:udp` suffix, so a session's later flows skip the echo; tag notes as for a CONNECT.

**One vendor association per flow (Open decision 5).** Each flow opens its own (`open_udp_association`: about four round trips in all, the TCP connect, greeting, credentials and ASSOCIATE), in the vendor session its row renders, which has the same name on every gateway. One exit per session then needs Plainproxies to give the same exit to concurrent associations with one session username: *unverified* (only HTTP :8080 against SOCKS5 :1080 was checked), so it is checked before building (Size, step 0). SOCKS5 clients that open an association per QUIC connection (some Go HTTP/3 clients do) already rely on it.

### The 101

```
HTTP/1.1 101 Switching Protocols
Connection: Upgrade
Upgrade: connect-udp
Capsule-Protocol: ?1
X-Octoprox-Proxy-Id: ...      (and the other exit lines when the project has exit headers on)
```

No `Content-Length` (RFC 9297). `_exit_headers(project, decision)` is appended as on a CONNECT's 200, so CONNECT-UDP clients get `X-Octoprox-Proxy-Id` per QUIC connection, which SOCKS5 replies cannot carry. The timer stops there: a flow's latency is its setup time.

### The capsule bridge

- **Format (RFC 9297 section 3.2, RFC 9298 section 5).** A capsule is a type varint, a length varint and a value. A DATAGRAM capsule (type 0) holds a Context ID varint and the UDP payload, context 0 meaning a plain payload: 4 bytes of overhead on a 1200-byte packet.
- **Client to vendor.** One task per flow reads the client's `StreamReader` in chunks (bytes already buffered first) into a sans-IO parser that yields every whole capsule in a chunk: one await per chunk, not per capsule. A context-0 payload leaves at once on the flow's upstream socket, under a prebuilt SOCKS5 header naming the target. Dropped and counted: a non-zero context (nothing registers one); a payload over 1500 bytes, discarded without buffering (RFC 9298 section 5 allows it; masque-go and Oxylabs drop at 1500); a send under write pressure, as the relay drops. Unknown capsule types are skipped without buffering (RFC 9297: MUST skip). A context-0 payload over 65527 bytes (RFC 9298: MUST abort), a broken varint, or a capsule cut by EOF closes the flow. The reader never waits on the vendor side: a queue there is the hidden delay this design avoids.
- **Vendor to client.** The upstream socket is connected to the vendor relay's address (DF and ICMP below), so the kernel delivers only datagrams from that IP and port, which meets RFC 9298 section 3.1's source check. The callback checks that RSV and FRAG are zero and the header's port is the target's (and its address, for an IP target), strips the header and writes one capsule, header and payload in one write. When the client transport holds more than the cap, the datagram is dropped and counted (`write_pressure`), never queued (RFC 9298 section 6: SHOULD NOT queue packets to batch them). asyncio and uvloop set `TCP_NODELAY`, so small capsules leave at once.
- **Backpressure.** The client socket gets `TCP_NOTSENT_LOWAT` of 16 KiB, so the kernel stops taking writes early and the backlog shows in the transport's own buffer, where the cap of 64 KiB sees it. The critic measured on Linux 6.10 with uvloop and a 1 MB/s reader, with the relay's 256 KiB rule: without lowat the rule never fired and the kernel held about 1.5 s of queue; lowat 64 KiB left about 0.8 s; lowat 16 KiB about 0.33 s (about 64 KB in the kernel plus 256 KiB in the transport). With a 64 KiB cap the same arithmetic gives about 0.13 s (*unverified*: not run with 64 KiB, and the critic ran on container loopback, not an ENI). Constants, sized in staging (step 8). The macOS experiment showed the 256 KiB rule alone doing nothing while the kernel held the queue. Step 8 also measures the drop rate on an unimpaired path (Risks).
- **DF and ICMP.** Each flow's upstream socket is `connect()`ed to its one vendor relay address once the vendor association names it. The kernel then filters source address and port, and Linux reports ICMP errors on the socket: on an unconnected UDP socket without `IP_RECVERR` it reports none (kernel `udp_err`, read in the source by the critic, not run). The socket also sets `IP_MTU_DISCOVER` to `IP_PMTUDISC_DO` where Linux offers it (RFC 9298 section 3.1: no IP fragmentation, DF MUST be set if possible). asyncio and uvloop deliver a send-side `OSError` and an ICMP error alike, through `error_received`, so it tells them apart: `EMSGSIZE` is an oversize datagram, dropped and counted (`size`) while the flow goes on (section 3.1: overly large datagrams are silently dropped, and QUIC's path MTU discovery sees them as lost); `ECONNREFUSED`, `EHOSTUNREACH` and `ENETUNREACH` mean the vendor relay is gone and end the flow (section 3.1: close the stream when the socket is unusable); any other error is counted as `socket` and the flow goes on.
- **Metering.** One `TrafficMeter` per flow with `target_host`, fed UDP payload bytes (no capsule or SOCKS5 header) as the relay counts them: plain integers, flushed every 64 KiB and on the relay's 5 s sweep. A flush ends the flow when the meter refuses (a traffic cap with the interrupt action) or the connector no longer takes UDP. The completion carries `target_host`, so the Hosts page and exit-reputation site counts take one request per flow under its site, as for a CONNECT: no `(http/3)` row, no QUIC name reading. As for an association: no demand on cloud pools, no `LocalOutcomes`.
- **Lifetime.** A flow ends on client EOF, vendor control EOF, 120 s with no datagram either way (the relay's `UPSTREAM_IDLE_SECONDS`; RFC 9298 asks for no idle close under two minutes), a flush that ends it, an unreachable error (DF and ICMP), or gateway stop (its listener task cancelled). It then closes the socket and both TCP connections and completes once.
- **Cap.** Each flow holds one UDP socket, counted in 7.1.0's per-gateway socket cap (`proxy.udp_relay.max_sockets`, default 12,000) with the SOCKS5 relay's sockets, so one bound covers both front ends' UDP ports. Its slot is taken before routing, so a refusal costs nothing, and the socket is bound once the vendor association names its relay. A flow also holds two TCP connections the cap does not count, the client's and its vendor control connection: at the default that is up to 36,000 file descriptors and 12,000 vendor control connections per gateway, where `config.py`'s reasoning (an association takes 2-3 sockets, so some 4,000 associations) assumed far fewer. So for flows the cap bounds ephemeral ports, not file descriptors or vendor connections. Whether gateways' open-file limits allow that is not checked; step 8 measures it, and a separate flow bound is added only if staging shows file descriptors or vendor connections running out first.

### QUIC over a TCP hop

- **Correctness (the experiment: loopback, aioquic 1.9.3 at both ends).** 180 of 180 HTTP/3 downloads completed with checked bodies over direct UDP, a SOCKS5-style relay and capsules over TCP. On a clean path the TCP leg cost nothing measurable. A TCP stall became delay, never loss: 50 ms stalls fired no PTO at one stall per 1000 capsules and 5 needless PTOs at one per 200; 200 ms stalls about one needless PTO each (40 of about 38,000 packets); 1 s stalls three each; no window cut anywhere. A slow reader became a hidden queue (smoothed RTT 110-135 ms against about 40 ms over UDP) until the kernel buffer was capped: hence the backpressure rules.
- **Limits.** Not tested: quic-go over the TCP leg under loss (the Go probe ran on a clean loopback only, 4 MiB in 19-28 ms), Google's congestion control reacting to RTT jumps, real VPC or internet loss, many flows at once. On lossy internet paths one testbed (Holzinger et al., ANRW '26, as the research read it; not checked here) measured about 100 ms of tail delay under loss for reliable tunnels. Over HTTP/1.1 each QUIC connection has its own TCP connection, so a stall holds up only that one. Each QUIC connection also pays the setup an ASSOCIATE pays once per session.
- **RFC 9298 section 6** says UDP proxying SHOULD use HTTP/3, since loss recovery nests over TCP. Phase 1 goes against that SHOULD on purpose, for reach; phase 2 is the RFC's way. Clients that can send UDP to a gateway are better served by SOCKS5 UDP, and the docs say so.
- **MTU.** The client leg carries no per-datagram UDP header; the vendor leg adds the SOCKS5 header (7 bytes plus the name, 21 for www.google.com). quic-go over a custom packet connection sends 1280-byte packets with no path MTU discovery (read in a quic-go fork by the research), which fits. The 1500-byte payload limit plus the SOCKS5 header (21 bytes for www.google.com) plus 28 bytes of IP and UDP header is over a 1500-byte path MTU, so with DF set, `EMSGSIZE` is the normal case for large packets, not an edge case. The phase 1 clients are curl and curl_cffi (ngtcp2): their packet sizes, and whether their path MTU discovery copes through the proxy, are *unverified*; step 0 records them.
- **CPU (macOS, uvloop, saturation).** Capsule parsing about 4.4 us per datagram up, wrapping about 5.0 us down, against 7-8 us for the relay; Python's own share about 1-1.5 us, the rest kernel. Linux and Graviton unmeasured: the staging benchmark measures the real code.

### Security

- RFC 9298 section 7: authenticated users only (Proxy-Authorization, as for CONNECT); IP literals that are not global unicast (loopback, private, link-local, multicast, broadcast) refused with `destination_ip_prohibited`; names resolved by the vendor at the exit, as for a CONNECT. Section 7 also names the proxy's own addresses: the gateway never sends to the target itself, only to the vendor relay, whose exit does the sending, so its own addresses (a pod range Python counts as global among them) are not reached through a flow and get no check of their own.
- IP-literal targets skip the QUIC name reading (Open decision 11), so a domain blacklist sees only the IP for them, as for a CONNECT to an IP; SOCKS5 UDP reads the ClientHello name instead. A UDP proxy keeps sending to a flooded target: bounded by 443 only, one target per flow, traffic caps, the socket cap and the vendor's own limits.
- For these clients the SOCKS5 UDP weaknesses go: no trusted source address, no client-facing UDP ports, no reflection toward a shared IP, no pod IP disclosed.
- **New exposure.** Through internet-facing balancers (a public proxy balancer open to any address, with credentials its only control), HTTP/3 out of residential exits becomes usable from anywhere with a project's credentials (Open decision 1).
- **Request smuggling.** The strict parsing above: exact Upgrade token, no body, no duplicates, no lenient lines, the default template only. One exchange per connection, closed on every refusal (RFC 9931 section 8 asks this for CONNECT; done here too), and nothing after the 101 is HTTP. No HTTP-aware front end sits before 8080 (nginx and L4 balancers forward TCP), so there is no second parser to disagree with (inferred). A TLS front must stay at layer 4 (Open decision 8): an HTTP reverse proxy (Caddy, Traefik, nginx in HTTP mode) may strip the Upgrade or parse the request itself, which brings the second parser back.
- **Capsule parser.** Size limits, skipping without buffering, malformed input closing the flow, and bounded buffers both ways, so a logged-in client that stops reading cannot grow gateway memory.
- Unchanged: the vendor relay address check (`is_global`, which counts some private cloud address ranges as global; outside this plan). Intercepting projects stay refused.

### PROXY protocol afterwards

CONNECT-UDP needs no client address, so the bundled cluster gets HTTP/3 through nginx with no PROXY protocol, per-gateway ranges or advertise host: as it is if step 0 shows curl_cffi carrying datagrams through an `http://` proxy, else with the TLS front Open decision 8 settles. PROXY protocol then serves only the cluster's SOCKS5 UDP clients (Open decision 7).

### Reused and new

Reused as built: `vendor_udp.open_udp_association` and its error classes, `socks5.udp_header` and `header_length`, the HTTP/3 echo (`relay_echo.py`, `RelayEcho` and its `:udp` cache, `verify_relay`, `follow_session`) and the TCP echo within the budget, the provider YAML `udp` block (`UdpSpec`), the connector's `udp_enabled` switch and the routing filter (`udp=True`), the meter and its batching, `_finish_request`, `_exit_headers`, `HttpAnswer` and the Proxy-Status helpers, the relay's sweep, the socket cap, failure classification.

New: the request parser, the capsule codec, the flow and its capsule client leg, lowat and the cap, connected upstream sockets with DF and ICMP handling, the whitelist routing rule, the 403 refusals, the switch, telemetry, docs, an e2e client, a curl_cffi interop test and the curl_cffi bump it needs.

## Changes by file

- New `api/core/capsules.py`: varints, `CapsuleParser.feed(data) -> list[bytes]` (context-0 payloads, drops counted), `CapsuleError` for what closes a flow, `datagram_capsule(payload) -> bytes`.
- New `api/core/connect_udp.py`: `ConnectUdpRequest.parse(method, target, version, headers)` (the rules above; raises `MalformedRequestError`, or `RefusedTargetError` carrying its status and Proxy-Status) and `UdpFlow`.
- `api/core/udp_relay.py`: what `UdpAssociation` holds that is not SOCKS5 (the end future, control watchers, flush, `takes_udp` and `hold` after flushes, counts, close once) moves once into a base, `RelayedRequest`, which `UdpAssociation` and `UdpFlow` extend. The vendor-side callback hands a checked datagram to a client leg: `UdpClientLeg` sends it unchanged to the client's address, `CapsuleClientLeg` strips the header and writes a capsule. The SOCKS5 path's per-datagram work stays as it is. `UdpRelay` takes both switches, with `admit()` (ASSOCIATE) and a new `admit_flow()`; the gateway builds `UdpRelayOff` only when both are off. The socket cap counts flow sockets. A flow's upstream socket is connected to its vendor relay, and its `error_received` splits `EMSGSIZE` (drop) from unreachable errors (end).
- `api/core/proxy_server.py`: `_read_headers` also keeps the raw header lines for the strict parser; the 7.1.0 branch calls `_connect_udp(...)` when the switch is on; `_serve_association`'s setup (route, check, vendor association) takes a target and an answer, shared by ASSOCIATE and CONNECT-UDP; `_FlowRequest` hooks beside `_AssociationRequest`; `_no_proxy_message(udp=True)` names the site when one is known.
- `api/routing/snapshot.py`, `api/routing/router.py`: `udp_capable` on the view; the no-whitelist rule only for UDP routing without a target; `udp_endpoint` and `takes_udp(connector_id)` take the flow rule.
- `pyproject.toml`: the curl_cffi runtime pin, 0.16.3 today for the MITM engine (`api/core/mitm/cffi_relay.py`), raised to the latest 0.17+ release, which changes the MITM engine's libcurl and curl-impersonate build; its tests run and its new defaults are adopted.
- `api/core/config.py`: `udp_relay_connect_udp: bool = False`, YAML `proxy.udp_relay.connect_udp`, env `OCTOPROX_UDP_RELAY_CONNECT_UDP`, flattened like the other `udp_relay` settings. No Kubernetes service-link name ends that way.
- `api/roles/gateway.py`: the relay built from both switches; one info line naming which front ends are on.
- `api/models/system.py`, `api/core/telemetry.py`: below. `config/prod.yaml`: a commented line under `udp_relay`.
- No migration, unless Open decision 1 (b).

## Metrics and logs

- `GatewaySnapshot` gains live flows, flow setups and setup seconds, and refusals by reason. Prometheus: `gateway_connect_udp_flows`, `gateway_connect_udp_setup_seconds` (count and sum), and refusals with the switch on in a new family, `gateway_connect_udp_flow_refused_total{reason}` (`malformed`, `port`, `address`, `cap`, `no_udp_connector`, `held_without_udp`, `intercepting`), as `gateway_udp_associate_refused_total` does for ASSOCIATE. The 7.1.0 counter, `gateway_connect_udp_refused_total`, keeps its meaning: requests answered 501 with the switch off, the demand signal. Bytes, datagrams and drops go to the existing `gateway_udp_bytes_total{direction}`, `gateway_udp_datagrams_total{direction}` and `gateway_udp_dropped_total{reason}`, the last gaining `context` and `size`.
- Failures carry method `CONNECT-UDP`. The cap's refusal warns at most once a minute, as the relay's does.

## Tests

Unit:
- `tests/core/test_capsules.py`: varints of 1, 2, 4 and 8 bytes; a DATAGRAM split across chunks at every byte; several capsules in one chunk; a non-zero context dropped; an unknown type skipped across chunks without buffering; a 1501-byte payload discarded; 65528 bytes aborts; a capsule cut by EOF is an error.
- `tests/core/test_connect_udp.py`: each parsing rule (method, version, the Upgrade token and its duplicates, the Connection list, Host count, Content-Length, Transfer-Encoding, Content-Type, lenient lines, both target forms, trailing slash, query, percent-decoding, IPv6 with `%3A`, brackets, zone IDs, a 256-byte name, port forms, 443) and the address refusals.
- `tests/core/test_udp_relay.py`, flow part: round trip; lowat set on the client socket; a drop at the cap and never a queue; idle 120 s ends it; `EMSGSIZE` drops a datagram and the flow goes on; client EOF, vendor EOF, cancellation, an unreachable error, a refused flush and a connector that stops taking UDP each close everything and complete once; a reply from another source, port or address dropped. The SOCKS5 tests pass unchanged.
- `tests/core/test_proxy_server_connect_udp.py` (built like `test_proxy_server_socks5.py`): dispatch never reaches `_handle_http`; 407, 400, 403, 501 with the switch off, 503 at the cap; the 101 with exit headers; each logged refusal's entry with method `CONNECT-UDP`.
- Routing: a whitelist connector takes UDP to a listed site and not to others; UDP routing without a target still leaves it out; `udp_endpoint` and the flush check accept a whitelist flow; a blacklisted site gets 502.
- `tests/core/test_config.py`, `tests/core/test_telemetry.py`.

End to end:
- `tests/e2e/harness.py`: a `ConnectUdpClient` (request, 101, capsules both ways) beside `UdpClient`. `tests/e2e/fakes.py`: `TlsFront(_Server)`, a TLS-terminating TCP forwarder standing in for a balancer.
- New `tests/e2e/test_connect_udp.py` on `start_all_in_one` and `start_split`: a round trip through `FakeSocksUpstream` and `FakeUdpTarget`; bytes and the request under the site in project totals; a vendor refusal on the Failures page; a traffic cap ending the flow; the TCP echo path, then the HTTP/3 echo path; a CONNECT and a flow with the same `-sessid-` reaching the vendor with the same username.
- Interop: curl_cffi with `http_version` v3only, through `TlsFront` or straight to 8080 as step 0 decides, to `FakeQuicEcho`: an HTTP/3 200 with the switch on. curl_cffi is already a runtime dependency (the MITM engine, pinned at 0.16.3), so the test needs the runtime pin raised to 0.17+ (`CurlProxyType.HTTPS3` and the `https://` proxy path came in 0.17.0), with the MITM engine's tests run and its API checked then.

Manual, once: curl_cffi from outside through a TLS-terminating balancer to a real site.

## Docs

Public pages, behaviour and settings only, and nothing about phase 2:
- `docs/connecting.md`: HTTP/3 through CONNECT-UDP, for clients that cannot send UDP to the gateway: curl_cffi with an `https://` proxy and v3 or v3only, the target path, one site and port 443 per request, refusals with Proxy-Status, exit headers on the 101; QUIC rides TCP to the gateway, so SOCKS5 UDP is better where it reaches; how to choose.
- `docs/configuration.md` (the switch); `docs/deployment.md` and `docs/kubernetes.md` (works through L4 balancers, nginx and Docker; whether curl_cffi needs an `https://` proxy, and so a TLS front, follows step 0 and Open decision 8; a TLS front must terminate at layer 4 and offer HTTP/1.1 only, or no ALPN).
- `docs/domain-filtering.md` (whitelists work for CONNECT-UDP), `docs/metrics.md` (families, method `CONNECT-UDP`, Hosts per site), `docs/traffic-limits.md`, `docs/rate-limiting.md`, `docs/exit-reputation.md`, `docs/location-routing.md`, `docs/tls-interception.md`, `docs/architecture.md`.
- Release note through `./scripts/release.sh`, which Ivan runs.

## Rollout

- A minor release. No migration and nothing new in the feed, so it rolls as usual. The switch ships off: nothing changes on upgrade, and CONNECT-UDP requests keep their 501 and count.
- An operator turns it on per deployment (env or YAML) and restarts the gateways.
- Fall back: the switch off (501 again). Turning `udp_enabled` off on a connector (MCP or the HTTP/3 switch), or removing `udp` from its provider YAML, sheds both front ends' live UDP within about 5 s.

**Existing SOCKS5 UDP clients.** They can stay on SOCKS5 UDP; nothing in phase 1 needs them to move. The research probe showed a 135-line quic-go packet connection working over CONNECT-UDP (loopback: 20 concurrent requests, 407 and 403 reaching the caller's errors, `X-Octoprox-Proxy-Id` from the 101). A SOCKS5 UDP client that moves to CONNECT-UDP must close each tunnel when its QUIC connection ends, honour read deadlines and own its HTTP/3 dialer, since some Go HTTP clients refuse HTTP proxies for HTTP/3.

## Size

Upper range, focused agent work including tests and one review round, built alongside SOCKS5 UDP:

| Step | What | Size |
|---|---|---|
| 0 | Checks first: two concurrent Plainproxies associations with one session (same exit?); curl_cffi carrying datagrams after a 101 through an `http://` proxy, and the HTTP version it speaks to an `https://` proxy (ALPN); curl's and curl_cffi's QUIC packet sizes through the proxy. Already answered by the 7.1.0 run: curl_cffi sends the request through an `http://` proxy, and after a 501 v3 falls back while v3only fails | 1 day |
| 1 | Parser, hand-off from the 7.1.0 branch, switch, 400/403/407 paths; tests | 1.5 days |
| 2 | Capsule codec; tests | 0.5 day |
| 3 | `RelayedRequest` base moved once, `UdpFlow`, capsule client leg, lowat and cap, connected upstream socket, DF, `error_received` split, idle; tests | 3.5 days |
| 4 | Handler: shared setup, whitelist rule, 101, completion, refusals, cap; tests | 3 days |
| 5 | Telemetry | 0.5 day |
| 6 | e2e on both layouts, `TlsFront`, curl_cffi interop; the curl_cffi runtime bump with the MITM engine's tests | 3 days |
| 7 | Docs and release note text | 1.5 days |
| 8 | Staging: lowat and cap between two pods with a slow reader and on an unimpaired path, capsule CPU on a gateway's loop, file descriptors per flow, curl_cffi from outside | 2 days |
| 9 | Review round and its fixes | 1.5 days |

Total: up to 18 days, about 3.5 weeks. Open decision 8 (b) adds up to 1.5 days, (c) up to 3 (rough). Open decision 1 (b) adds up to 1.5 days (migration, API, MCP, UI with phone checks, docs); 5 (b) up to 2 days.

## Risks

- **Few clients.** Over HTTP/1.1 it is the curl family and hand-written clients. curl's path is experimental and had bug and security reports in 2026; curl_cffi documents it for `https://` proxies only. It sends the request through an `http://` proxy (7.1.0 run), but if it carries no datagrams that way, an install without a TLS front reaches none of them (Open decision 8).
- **curl_cffi bump.** The interop test needs curl_cffi 0.17+, and the MITM engine runs on the same pin: the bump changes its libcurl and curl-impersonate build.
- **The 64 KiB cap drops on healthy fast paths.** With no impairment the experiment saw the bridge's TCP write buffer peak at 287-357 KB in 10 MB downloads, and noted a 256 KB rule would sometimes drop even then. 64 KiB with a 16 KiB lowat trades hidden queue for drops on fast flows; step 8 measures the drop rate on an unimpaired path as well as with a slow reader.
- **QUIC inside TCP.** Against RFC 9298's SHOULD; head-of-line delay on lossy internet paths; a lowat or cap sized wrong turns a slow reader into a hidden queue.
- **Vendor cost per flow.** A vendor association per QUIC connection: more vendor connections and setup per session, against vendor limits nobody knows. One exit per session rests on the step 0 check.
- **Wider exposure** through internet-facing balancers (Open decision 1).
- **Two client-facing UDP paths** to secure, document and support, failing differently (SOCKS5 reply codes against HTTP statuses).
- **Names left unresolved** (Open decision 3): a name the exit cannot resolve fails as a QUIC timeout after a 101.
- **Strict parsing** may refuse a harmless variant of a real client (IPv6 brackets, say); only curl_cffi is tested.
- **CPU per datagram** in Python on Linux, unmeasured.

## Open decisions

1. **Who may use it.** (a) Parity with TCP CONNECT: with the gateway switch on, any project with a connector that takes UDP; credentials are the control, as for CONNECT. (b) A per-project opt-in on top: a project setting, a migration, API, MCP and UI. Trade-off: (a) adds nothing and guards UDP as TCP through the same exits is guarded; (b) keeps HTTP/3 from internet balancers off for projects that never asked, for up to 1.5 days and one more setting. **Recommend (a):** the connector's HTTP/3 switch and the gateway switch are already two opt-ins, and traffic caps cover misuse as for TCP.
2. **The gateway switch.** (a) Its own, `proxy.udp_relay.connect_udp`, off by default in code and independent of `proxy.udp_relay.enabled` (SOCKS5 UDP); the four compose files ship it `false` and commented, like the relay. (a2) As (a), but the compose files ship it on. (b) No switch: on wherever a connector takes UDP. (c) Under `proxy.udp_relay.enabled`. Trade-off: (a) keeps upgrades inert, as 7.1.0 made the relay, and a Docker install turns it on with one line, without SOCKS5's ports and advertise host; (a2) gives Docker installs HTTP/3 from the internet out of residential exits at upgrade wherever a connector already has its HTTP/3 switch on for SOCKS5 direct-reach clients, against 7.1.0's rule that each deployment opts in, and may not work there anyway without a TLS front (Open decision 8); (b) turns HTTP/3 from the internet on at upgrade wherever a UDP connector was set for direct-reach clients; (c) ties a setting with no network needs to one that has them. **Recommend (a).**
3. **Names in the vendor header.** (a) Forward names unresolved (ATYP 3), IP literals as given; the vendor resolves near the exit. (b) Resolve on the gateway before the 101, as RFC 9298 section 3.1 says, and still forward the name. (c) Resolve and forward the IP. Trade-off: (a) is what TCP does today and keeps country domains on servers near the exit, but departs from a MUST and answers 101 for a name nobody can resolve; (b) is compliant on paper, adds a lookup per flow on the gateway's own DNS (split-horizon in some installs), lets clients probe internal names (101 against `dns_error`), and proves only that the gateway can resolve; (c) adds wrong geography (an AU exit reached a European Google server, about 300 ms more per round trip, measured on 2026-12-11). **Recommend (a)**, documented.
4. **Ports.** (a) 443 only, refused with 403 before routing. (b) Any port, as RFC 9298 allows. (c) 443 plus a configured list. Trade-off: (a) matches the SOCKS5 relay and keeps residential exits from becoming a general UDP relay (DNS, NTP, floods) that risks vendor accounts; HTTP/3 on other ports is rare (*unverified*). **Recommend (a).**
5. **Vendor associations.** (a) One per flow. (b) Pooled per vendor session on a gateway, shared by reference count, each flow with its own upstream socket. Trade-off: (a) is simple, its lifetime the flow's; (b) saves about four vendor round trips for a session's later flows on the same gateway, which ClusterIP and balancers rarely give, and ties flows together (one vendor EOF ends all). **Recommend (a)**; (b) if vendor connection counts or setup time show up.
6. **Refusal statuses.** (a) A site the connector's domain filter keeps out gets CONNECT's 502 NO_PROXY_AVAILABLE; refusals CONNECT has no equivalent of take RFC 9209's recommended status (403 `http_request_denied` for the port and the three by-design reasons, 502 `destination_ip_prohibited` for an address), out of the failure log. (b) A new 403 for a blocked site too, on CONNECT as well. (c) 502 for all, the Proxy-Status naming the reason. Trade-off: clients abort on any non-101, so statuses matter mostly to people and logs; (a) leaves CONNECT as it is; (b) is clearer for a blocked site but changes an answer existing clients may parse; (c) needs no new status but calls a policy refusal a gateway error. **Recommend (a).**
7. **PROXY protocol once CONNECT-UDP exists.** (a) Keep it for the cluster's SOCKS5 UDP clients (anti-detect browsers, tun2socks and some Go HTTP/3 clients speak only SOCKS5). (b) Retire it in the release after phase 1: `proxy_protocol.py`, its hooks, the nginx line, the compose switch and the docs go. Trade-off: (a) costs only upkeep; (b) ends forged-address trust and lockstep cluster upgrades for good, but the removal is itself a lockstep upgrade (nginx.conf, compose file and image together, a mismatch stopping all proxy traffic), and SOCKS5-only clients in the cluster lose HTTP/3. **Recommend (a)**, revisited if cluster users report no SOCKS5 UDP use.

8. **The TLS front.** curl_cffi documents CONNECT-UDP for `https://` proxies only; 8080 is plaintext on every bundled layout. If step 0 shows it carrying datagrams through an `http://` proxy, nothing is needed. Otherwise: (a) a TLS front the operator brings, documented only: it must terminate at layer 4 and offer HTTP/1.1 only or no ALPN, since the gateway has no HTTP/2 server and an HTTP reverse proxy may strip the Upgrade; (b) an `ssl` stream listener in the bundled nginx with an operator certificate, up to 1.5 days; (c) TLS on the gateway's 8080, told apart by its first byte, with a certificate per gateway, up to 3 days (rough). Trade-off: (a) costs nothing but leaves Docker and in-cluster installs without a ready client until the operator adds a front; (b) covers the bundled cluster only; (c) covers every layout but puts certificates on gateways. **Recommend: decide after step 0**; (a) if `http://` works, else (a) plus (b).
9. **Which variant gets the detailed plan.** (a) HTTP/1.1 first, HTTP/3 outlined, as this plan does. (b) The decision note's recommendation: plan HTTP/3 in detail for when standard MASQUE clients matter, and HTTP/1.1 only if internet clients behind UDP-blocking networks ask. Trade-off: (a) targets the reach gap SOCKS5 UDP leaves, with curl-family clients only; (b) follows RFC 9298 section 6 and the MASQUE clients, but needs UDP to the gateway, as SOCKS5 UDP does, and is the heavier build. **Recommend (a)**, with both triggers kept apart.
10. **What counts as demand.** (a) Refused requests from at least one project that is not a test on three or more days within a week, on a production install. (b) Any non-test request at all. (c) No counter threshold: only an outside ask. Trade-off: v3 clients fall back silently, so the counter alone never shows a complaint; (a) filters one-off experiments; (b) builds on a single try. **Recommend (a).**
11. **IP-literal targets and the QUIC name.** (a) As for a CONNECT to an IP: rules and the Hosts page see only the IP. (b) Read the ClientHello name for IP targets, as SOCKS5 UDP does (`quic_sni`), for the blacklist and the Hosts page. Trade-off: (a) is simpler and matches TCP, but lets a client pick IP literals to get past a domain blacklist; (b) closes that for readable Initials only (best effort, as in SOCKS5 UDP) and costs the name wait per flow. **Recommend (a)**, documented, since TCP CONNECT to an IP has the same gap.

Smaller choices this plan takes: the default template only; the authority ignored; Proxy-Authorization only, no `Authorization`; HTTP/1.1 only; bytes buffered before a 101 read as capsules after it; the 8 s setup deadline, one-attempt check and no session move shared with ASSOCIATE; a 1500-byte payload limit; lowat 16 KiB and a 64 KiB cap as constants sized in staging; DF set on the new path's sockets only, each connected to its vendor relay; the reply's port (and address, for an IP target) checked; no request cap beyond the socket cap unless staging shows the need; shared byte, datagram and drop families; the name `proxy.udp_relay.connect_udp`.

## Phase 2: CONNECT-UDP over HTTP/3 (outline)

Extended CONNECT over HTTP/3 (RFC 9220, `SETTINGS_ENABLE_CONNECT_PROTOCOL`) with HTTP/3 datagrams (`SETTINGS_H3_DATAGRAM`), so QUIC packets ride QUIC DATAGRAM frames and loss recovery no longer nests. What it takes:
- A UDP listener and a TLS certificate per gateway (8080 is plaintext today); the echo's certificate reload can carry over.
- QUIC-aware balancing: AWS NLB QUIC passthrough (since 2025-11, routing by a server ID the backend puts in its connection IDs), or source-address hashing in nginx stream, which works because nothing trusts the source; never plain 5-tuple balancing, which NAT rebinding breaks.
- QUIC termination in Python (aioquic 1.9.3 has extended CONNECT and HTTP/3 datagrams): a handshake per client plus decryption and encryption of every packet both ways on the gateway's loop. Unmeasured; likely the largest cost.
- Nested MTU: QUIC inside QUIC needs packet-size tuning (Oxylabs asks 1392 bytes outer, 1352 inner, PMTUD off, or connections hang silently); a datagram too big for a frame is dropped, never turned into a capsule (RFC 9297 section 3.5).
- Clients still need UDP to the gateway, as for SOCKS5 UDP; UDP-blocked networks keep phase 1 or HTTP/2.
- Authentication for clients that send no Proxy-Authorization (Firefox's masque proxies take no username or password): open.
- Reuses phase 1 after the request (routing, check, vendor association, flow, metering); only the client leg changes, QUIC datagrams instead of capsules.

Trigger: users of standard MASQUE clients asking (Apple Network.framework and URLSession relays, Firefox masque proxies, masque-go, curl `--proxy-http3`, httpcloak's MASQUE mode). A closed UDP port counts nothing, so asks are the only signal. Size: not estimated, since there is no design yet. The research calls it heavy: QUIC termination in Python, a certificate per gateway, server IDs in aioquic's connection IDs for NLB passthrough, plus infrastructure per deployment.

## Out of scope

- HTTP/2 Extended CONNECT: the gateway has no HTTP/2 server.
- Replacing SOCKS5 UDP, or changing its per-datagram path, its sockets' DF bit or its blacklist.
- URI templates other than the default; bound or multi-target UDP (connect-udp-listen); CONNECT-IP.
- Pooled vendor associations (Open decision 5 (b)).
- Client changes (each client owns its HTTP/3 dialer).

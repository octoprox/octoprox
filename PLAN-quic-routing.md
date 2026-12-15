# Per-connection routing for HTTP/3 (QUIC) - plan

Status: planned for after 7.1.0, not started. Decided by Ivan on 2026-12-15: HTTP/3 follows domain whitelists and blacklists exactly as TCP does. Built only when its trigger fires (When to build). Facts below were read in the 7.1.0 build's source (uncommitted on main) and in one Go QUIC client's source; *unverified* marks what nobody ran or read.

## Goal

Route each QUIC connection the way a CONNECT to its site is routed, so a domain whitelist and a domain blacklist mean the same for HTTP/3 as for TCP:
- A whitelist means "only these sites through this connector".
- A site that several connectors taking UDP allow may go over HTTP/3 through any of them, picked as TCP would pick.
- A site one connector blocks goes over HTTP/3 through another connector that allows it.
- Only a site that no connector taking UDP allows is refused, at once, so the client uses TCP.

What 7.1.0 does instead. An association picks one connector and one vendor session before any site is known. A connector with a whitelist takes no UDP at all (`ConnectorView._takes_udp`, `api/routing/snapshot.py:169-183`). A blacklist is applied per QUIC connection on the association's one connector: a blocked site is refused at once with a QUIC CONNECTION_CLOSE (CONNECTION_REFUSED), even when another connector would allow it.

Connectors A, B and C below all take UDP. A has a whitelist `google.com`, B has no filter, C has a blacklist `google.com`.

| Connectors | Site | 7.1.0 | After |
|---|---|---|---|
| A and B | google.com | Sessions bound to A: ASSOCIATE refused (`0x02`), HTTP/2 through A. Other sessions: HTTP/3 through B | HTTP/3 through A or B, the one TCP would pick (under sticky, the session's connector) |
| A and B | example.com | HTTP/3 through B | HTTP/3 through B, since A does not list it (unchanged) |
| A alone | google.com | ASSOCIATE refused (`0x02`); HTTP/2 through A | HTTP/3 through A |
| A alone | example.com | ASSOCIATE refused; TCP gets 502 | This QUIC connection refused at once; TCP gets 502, as today |
| C and B | google.com | If the association landed on C: refused at once, then TCP. On B: HTTP/3 | HTTP/3 through B |
| C and B | example.com | Through the association's one connector | Through C or B, the one TCP would pick |

Ivan rejected the narrower option: keep one connector per association and, on a whitelist connector, refuse every site it does not list. That bends the definition. A whitelist limits what goes through its connector; it does not stop those sites from going through another one.

## When to build

One precondition, which is also the trigger: a production install proves 7.1.0's HTTP/3 first. That means HTTP/3 has run through a canary there and is widened past it.

A need for a whitelist connector on HTTP/3 does not start the build before that. If one comes earlier, it goes to Ivan as a question.

No known install needs a whitelist on HTTP/3 today. Step 0 reads the domain filters of the projects that carry HTTP/3 when this is built.

## Decisions so far

- Ivan, 2026-12-15: HTTP/3 follows whitelists and blacklists exactly as TCP does. Agreed in principle: route each QUIC connection like a CONNECT. The gateway learns the site from the first packets, as it already does for the blacklist. It asks the router for that site and session, as TCP does. It opens the vendor relay on the chosen connector, or reuses one already open for the association. It refuses at once a site no connector taking UDP allows, so that site goes over TCP.
- Costs named to Ivan that day: an association may hold several vendor relays (one per connector or vendor session it touches); the location check, traffic limits and refusals move from the association to each connection; a new connection's first packets wait until its vendor relay is up; up to 2 weeks with review. The facts below raise the size (Size).
- Ships after 7.1.0, once a production install proves HTTP/3.
- Carried over from 7.1.0 unchanged: SOCKS5 UDP ASSOCIATE on the proxy port, the gateway's UDP relay off by default, UDP to port 443 only, intercepting projects refused, the per-gateway socket cap, the QUIC name reader, the instant refusal. Accepted on 2026-12-14 for blacklists and now true of both lists: a filter edit applies to new QUIC connections only.

## How it works

### Words used below

- **Association:** one client's UDP ASSOCIATE, as in 7.1.0: its control connection, its client-facing socket, and everything below.
- **Connection:** one QUIC connection, keyed as 7.1.0 keys a judged one: the SOCKS5 header's address plus the Destination Connection ID of its Initial or 0-RTT packets (`udp_relay.py:724`, `quic_sni.opening_packet`).
- **Vendor relay:** one vendor association (`open_udp_association`) in one vendor session, with its own meter. Keyed by its row id and the vendor username its route rendered; for a client without `-sessid-`, by the row id alone (Open decision 9).
- **Port:** one client source port of the association, as 7.1.0's `_upstreams` keys them (`udp_relay.py:569`). It keeps its connections, and from its first release its vendor relay and its upstream socket. All its datagrams go to that one vendor relay (Open decision 10 (c)).
- **The gateway's UDP relay:** `UdpRelay`, which holds every association's sockets, as in 7.1.0.

```
control: client --TCP--> gateway:8080   greet, auth, UDP ASSOCIATE
         gateway: admission (UDP relay on, location readable, no TLS interception, a connector takes UDP,
                  session not held to one that does not, a socket free), bind port P
         gateway -> client: 05 00 <address>:P               no connector chosen yet
data:    client:s1 --UDP [hdr IP1:443 | Initial]--> P       new connection (IP1, DCID1) on port s1: held, name read: www.google.com
         route www.google.com with the session and place, udp  -> row R, vendor session V   (as a CONNECT would)
         vendor relay (R, V) open? join it : open it (check, vendor ASSOCIATE in V)   the connection's datagrams wait
         port s1 binds to vendor relay RV, its upstream socket opens; the waiting datagrams leave in order
         later datagrams from s1, short headers included --> upstream (s1) --> vendor relay RV --> site
         client:s2 --> new connection to a site R blocks -> route -> row Q, session V' -> vendor relay (Q, V') ...
```

### The ASSOCIATE (Open decision 1 (a))

`_associate` keeps its admission order (`proxy_server.py:958-1004`): the gateway's UDP relay off answers `0x07`; the request info is set; an unreadable location is refused and logged (`0x02`); an intercepting project is refused by design (`0x02`). Two checks move here from `_route_association` (`proxy_server.py:1110-1130`). Both run before the bind, need no site and are counted only, as today:
- No connector of the project takes UDP (`has_udp_connector` without a site). It now counts whitelist connectors. It no longer asks reservations: each connection's route applies them with its site.
- The session is held to a connector that takes no UDP (`held_without_udp`, Open decision 3).

Then the bind (no port or socket free, or the socket cap: `0x01`, as today), and at once the success reply naming the port. No connector is chosen, no vendor is asked and no check runs before the reply.

What the reply promises now: the gateway takes this project's datagrams on that port from the client's address, and routes each QUIC connection on its own. It no longer promises a working vendor relay. The refusals that need a site or a vendor move to each connection (Refusals): no proxy for the place, quarantine, traffic limit, exits avoided, vendor refusals and timeouts, the location check. `ASSOCIATE_SETUP_SECONDS` goes, and `gateway_udp_associate_seconds` then measures admission and the bind only.

Under Open decision 1 (b), one vendor relay also opens before the reply, within today's 8 s. That is only for a row the association's connections will most likely use whatever the site: its pinned row, or its sticky session's held row, when that row's connector takes UDP and has no domain filter. A site's exit reputation can still route a connection elsewhere. It opens by the same setup as every other vendor relay. If it fails, the reply is still success, and each connection then routes on its own.

### A new connection

The gateway's UDP relay stays callbacks for every datagram (`udp_relay.py:6-9`). Only a new connection adds a task, which its association owns.

1. **Name.** The datagram passes today's checks: source address, header, port 443. A header naming a site (ATYP 3) gives the name at once. Otherwise the connection's datagrams wait while `QuicNameReader` reads its ClientHello: at most 4 datagrams or 50 ms (`NAME_DATAGRAMS`, `NAME_WAIT_SECONDS`), as 7.1.0 does on blacklist connectors. The difference: every connection with an IP in its header now waits for its name, on every association, since its route depends on its site.
2. **Route.** Once the name settles, a connection on a port with no upstream socket yet first meets the gateway's socket cap: at the cap it is refused at once (`at_capacity`), before any route or vendor work, as 7.1.0 checks before a new port's first send (`udp_relay.py:885-888`). Then the association starts one task for the connection. The task sets its own request info (method `UDP ASSOCIATE`, target `site:443`, the session and place), so its failure-log entries never depend on which context a datagram callback ran in.
   - On a port not yet bound, it calls `select_proxy_for_project(project, sessid, target_host, location, pinned_proxy_id=..., udp=True)`: the call a CONNECT makes, with `udp` set. `target_host` is the header's name, else the ClientHello's name, else the header's IP literal (Open decision 5). It is never None: None skips every domain filter and every reservation's host test (`router.py:629, 645`). The first route to return on a port binds the port to its vendor relay.
   - On a port already bound, it does not route again. It asks whether the port's row takes the site, as a CONNECT pinned to that row would (the same select with `pinned_proxy_id` set to the row). If so, the connection joins the port's vendor relay. If not, it is refused at once (`port_conflict`, Open decision 10). A Retry, or a ClientHello sent again, arrives under a new connection ID on its port, so it stays on its vendor relay, which its Retry token needs: the server bound the token to the exit it saw.
3. **Vendor relay.** The route names a row and the vendor session it rendered. The association looks the vendor relay up by key. If it is open, the connection joins it. If it is opening, the connection waits for it. Otherwise the association adds it to its map before the first await, so no lock is needed, and starts its task (Vendor relay setup). A vendor relay whose setup failed leaves the map at once and unbinds its ports. The next connection routed to that key tries the vendor again, as a CONNECT does.
4. **Release.** When the vendor relay is ready, the connection is released. A port's first release opens its upstream socket, not its first datagram, so a refused connection costs no socket. A release that finds the socket cap reached meanwhile is refused at once too (`at_capacity`). The waiting datagrams then go out in order. While it waits, a connection keeps its first 8 datagrams (`WAIT_DATAGRAMS`, new) and drops later ones (`waiting`): those are retransmissions, which QUIC repeats anyway.

Each connection's whole wait (name, route, vendor relay setup and check) has one deadline, counted from its first datagram: `CONNECTION_WAIT_SECONDS`, new, 4 s. Past it the connection is refused at once (`timeout`), so the client falls back to TCP before its own handshake timeout gives up. quic-go's default handshake idle timeout is 5 s (*unverified* for the quic-go forks some clients pin; step 0). The release is event-driven: the task finishing releases the datagrams, and no timer polls.

### Datagrams after that

- A datagram whose first packet belongs to a known connection (a retransmitted Initial) follows that connection's state: sent on its port, kept while it waits, or refused again.
- A datagram with no opening packet goes to its port's vendor relay. These are short headers, Handshake packets, Initials that do not decrypt under their own ID, 0-RTT alone (`udp_relay.py:718-738`), and long headers of a QUIC version other than v1 or v2, which open no connection (`quic_sni.py:232-233`).
- On a port with no vendor relay, such a datagram is dropped (`unrouted`, new), with no refusal: the instant refusal needs a v1 or v2 Initial. In 7.1.0 these passed, because there was one vendor relay. So a client on another QUIC version, or one whose header names a site but whose Initial cannot be read, gets no HTTP/3 and no fast fallback: it waits out its handshake timeout before using TCP.
- A port that shows up with short headers only (the client's address changed) has no vendor relay, and is dropped. 7.1.0 would have sent it to its one vendor relay (Out of scope).

### One exit per session

The route is the TCP select, so a session keeps one exit wherever TCP keeps one:
- **Sticky with `-sessid-`.** The session's binding decides when its row lets the site through and takes UDP. The connection then reaches the same row and renders the same vendor session username as the session's TCP (`provider.py:234-311`). That is one exit with a vendor that gives one session the same exit on its HTTP and SOCKS5 ports (Plainproxies: checked 2026-12-11 for one session). When the bound row blocks the site, the binding moves, as a TCP request for that site moves it (`sticky.py:277-280`), but among connectors that take UDP; the session's TCP then follows (Open decision 2). A client that associates only after an HTTP/2 answer advertised HTTP/3 (Alt-Svc) has its session bound by TCP already.
- **Held to a connector without UDP.** Refused, never moved (Open decision 3).
- **Pinned (`-prxy-`).** The pinned row, if it lets the site through; otherwise the connection is refused, as a pinned CONNECT gets 502. One vendor relay per association.
- **No `-sessid-`.** Each render mints a fresh vendor session (`provider.py:288`), so the association keeps one per row: a route to a row it already has a vendor relay on joins it. This is 7.1.0's one render per association, now one per row (Open decision 9).
- **Strategies without session memory** (all but sticky): a port's first connection is picked as TCP picks per request; later connections on that port join its vendor relay when its row takes their site. Each new row is a new vendor relay, up to the cap. A client that opens one socket per QUIC connection makes each of its connections a port's first.
- **Sweep hold.** Each 5 s sweep keeps the binding of the vendor relay the session was routed to last, not each one's. `keep()` already refreshes only a binding to that row or to none (`sticky.py:303-313`).
- **Generation moves.** The select renders generation 0 (`router.py:323`), so a session's route keeps its vendor relay key after a TCP generation move, and its connections stay on the live vendor relay's vendor session. A vendor relay opened later, after its predecessor ended, follows the move through both check paths, as today. That is 7.1.0's accepted divergence, now per vendor relay instead of per association.

### Vendor relay setup and its location check

One task per vendor relay, owned by the association, runs what `_serve_association` runs today (`proxy_server.py:1006-1108`), once per vendor relay instead of once per association:
- Under its own budget, `CONNECTION_WAIT_SECONDS` from its start, whatever time its first connection has left after a slow route. Its request info has target `udp`, since the vendor session failed, not the site.
- The check, when `verifier.applies(project, location, proxy)`: the HTTP/3 echo through the vendor relay once it is up while the echo advertises `h3` (`follow_session`, then `verify_relay` within `min(RELAY_ECHO_SECONDS, time left)`), else the TCP echo before the vendor association, one attempt (`attempts=1`). The TCP echo gets the time left minus a vendor reserve: today 3 s of 8, resized to fit 4 s in step 0 (`VENDOR_ASSOCIATE_RESERVE_SECONDS`).
- Then the vendor association (`_open_vendor_association`, wrapped in the budget, since `open_udp_association` has none of its own), the meter on the vendor relay's row, and the tag note (`tag_notes.note`).
- On failure, every connection waiting on it is refused at once. The failure is logged once, as an association's is today (`_association_failed`, `_refuse_exit`), with its proxy and target `udp`, and it completes as a failed request.
- A setup that succeeds with no connection left waiting (each refused at its deadline, evicted, or at the socket cap) closes the vendor relay at once. Its meter finishes and no completion is published, as for a request whose client went away (`client_gone` in `_finish_request`).
- Verdicts are cached per project, row, session and place (`preflight.py:609-619`; the HTTP/3 echo's under `:udp`). A vendor relay on a vendor session already checked costs no echo; one on another row or session pays its own. A client without `-sessid-` gets no cached verdict, since that key is None for a rotating render, so each of its vendor relays pays an echo. The HTTP/3 echo's cost (8-25 ms of gateway CPU on Graviton, *unverified*) is now paid per new vendor relay.
- The verifier's retry select passes no `udp` (`verifier.py:337-370`), so vendor relays keep one attempt.
- The task then waits for the vendor relay's end and completes it in its `finally`, as `_serve_association` does today. Cancelling the task (association close, gateway stop) still completes it once.

### Ends

- **The association ends** when the client closes its control connection or the gateway stops. `_associate`, the client handler task, waits for that end. It then cancels the association's route and vendor relay tasks and gathers them before it returns. Cancelled, they stop at their next await, so shutdown never waits on a vendor; it waits only for their completions. `_cancel_client_tasks` awaits the handler tasks (`proxy_server.py:276-289`), so every vendor relay's completion and failure-log entry is published before the gateway disconnects its failure handler and stops its publishers (`roles/gateway.py:242-247`). The gateway's UDP relay's `stop` still gathers only the short socket-wrap tasks (`udp_relay.py:398-408`).
- **A vendor relay ends** when its vendor control connection closes, when its meter refuses a flush (a traffic limit with the interrupt action), or when its connector no longer takes UDP. It never ends for idleness: it lives until its association ends, as 7.1.0's one vendor association does. Only that vendor relay ends (Open decision 7): its ports unbind, their upstream sockets close and their connections go, its vendor control connection closes, its meter finishes and it completes once. A traffic limit is logged as TRAFFIC_LIMIT_EXCEEDED, as today. The association and its other vendor relays go on.
- The ended vendor relay's answered connections cannot be told: the gateway has no 1-RTT keys and never sees a stateless reset token. Their datagrams find no vendor relay on their port (`unrouted`), and the client gives up at its idle timeout (30 s by default in quic-go). New connections are routed again: a connector over its limit, or one that no longer takes UDP, drops out of the select (`router.py:643-648`), so they go to another connector or are refused at once.
- A whitelist edit no longer ends anything: `takes_udp` stops reading the whitelist. Filter edits apply to new connections, as they do to running TCP tunnels.

### Sweep

The existing 5 s sweep (`udp_relay.py:609-621`), per association: close upstream sockets idle for 120 s, which unbinds their ports; forget connections idle for 30 s; flush each vendor relay; end a vendor relay whose meter refuses or whose connector no longer takes UDP; hold the binding of the vendor relay routed to last. No new timer.

### Metering, requests and counts

- One `TrafficMeter` per vendor relay, on its row: an in-flight count per vendor relay (`least_used` sees it), bytes on its own connector and its traffic limit, and host rows per site through that meter (`metering.py:345-360`).
- Counts are kept per vendor relay, by site (`SiteCounts` per vendor relay). The 64 KiB flush trigger stays per association and flushes every vendor relay.
- Each vendor relay is one request (Open decision 8): its latency is its setup time (route, check, vendor association), it holds one in-flight count while open, and it completes once on close, with no demand, as an association does today. An association that never opened a vendor relay counts no request, and neither does a vendor relay whose setup ended with no connection waiting.
- Each upstream socket still counts as one QUIC connection on its host row, per client port as today, now on its vendor relay's proxy (`record_host_request`). A connection whose name stays unknown still counts under `(http/3)`. Exit-reputation site counts are as today.

### Caps

- `MAX_UPSTREAMS` (16 per association) still counts ports, as in 7.1.0, but from a port's first datagram rather than from its socket. Past 16 the least recently used port goes, with its connections, their route tasks and its socket. So at most 16 ports hold state.
- At most 8 connections per port (`MAX_CONNECTIONS`, as today). An evicted connection has its route task cancelled and its waiting datagrams dropped. So an association runs at most 128 route tasks.
- The gateway's socket cap is met before a port's first route and again at its first release (A new connection): refused at once (`at_capacity`, warned as today), not dropped silently, since the Initial is in hand.
- `MAX_RELAYS`, new, 4 vendor relays per association, open or opening; a failed one has left the map and does not count. A route that needs a fifth is refused at once (`relay_cap`). Each vendor relay holds one vendor control TCP connection, outside `udp_relay_max_sockets`; 7.1.0 holds one per association.

### Seam and class shape

- `UdpAssociation` keeps the client side: the control watcher, the client-facing socket, its ports (`_upstreams` by client port, as today), vendor relays by key, its own tasks, its end and its sweep.
- New `_VendorRelay`: the vendor association and relay address, its hooks, the upstream sockets of the ports bound to it, its counts, its state (opening, ready, closed) and the watcher of its vendor control connection.
- `_Upstream` stays one per client port and keeps its connections (at most 8). It gains its vendor relay, set when the port binds, and its socket, opened at the port's first release. `_VendorSide` is unchanged: one upstream socket per port keeps replies apart, since two vendor sessions may share a relay IP and Plainproxies may answer from another port.
- The seam Protocol splits in two. `AssociationRoutes`, per association: `route(target_host, answer, deadline)` for a port's first connection, `takes(route, target_host)` for a later one (a miss is `port_conflict`, counted only), and `open(route, answer)`. `RelayHooks`, per vendor relay: `flush`, `count_connection`, `takes_udp`, `hold`, `finish`. `filters_names` and `allows` go, and with them the per-association verdict cache.
- `ClientAnswer` hands its writer to a `StreamAnswer` subclass, which `HttpAnswer`, `Socks5Answer` and `TunnelAnswer` extend. New `QuicAnswer(ClientAnswer)`: its `refuse` sends the instant refusal to the connections it stands for, one connection for a routing miss, every waiting connection for a vendor relay failure. Routing misses and vendor relay failures then run through the existing funnel unchanged (`_reject_no_proxy`, `_refuse_exit`, `_send_upstream_error`).

### Shared shape with CONNECT-UDP

PLAN-connect-udp.md moves the non-SOCKS5 parts of `UdpAssociation` into a `RelayedRequest` base: the end, the control watchers, flushes, `takes_udp` and `hold`, counts, closing once. This plan's `_VendorRelay` is that piece: one vendor association with its meter and its ends. Built first, it lets CONNECT-UDP's `UdpFlow` be a capsule client leg holding one `_VendorRelay`, so the code moves once. That plan's rule "no whitelist only where no target is known" also goes, since no UDP routing without a target is left. PLAN-connect-udp.md's step 3 is updated when this plan is approved (not done here).

### Reused and new

Reused as built: the SOCKS5 codec and `header_length`, `QuicNameReader` and `opening_packet`, `refusal()` with a new reason text, `open_udp_association`, the client-facing ports and their 60 s rest, `_Upstream` per client port with its connections, the select and its reason methods with `udp=True`, both check paths and their `:udp` cache, the meter and its batching, `_finish_request` and its `client_gone` path, tag notes, the sweep, the socket cap, the e2e fake vendor (it already grants several associations and records each username, `fakes.py:385-487`).

New: port binding, the vendor relay map, the per-connection route task and the per-vendor-relay task, the wait bound and deadline, `QuicAnswer` and `StreamAnswer`, the site argument of `has_udp_connector`, the counters below, docs and UI copy.

## Refusals

At the ASSOCIATE (unchanged rows keep their 7.1.0 codes):

| Situation | SOCKS5 reply | Failure log |
|---|---|---|
| The gateway's UDP relay off | `0x07` | no; counted `relay_off` |
| `-st-`/`-city-` without `-cc-` | `0x02` | yes, INVALID_LOCATION |
| Intercepting project; no connector of the project takes UDP (whitelist connectors now count, reservations no longer asked); session held to a connector without UDP | `0x02` | no; counted by reason |
| No port or socket free; socket cap | `0x01` | no; counted, warned |

Per connection, after the reply. "At once" means the 7.1.0 instant refusal: a server Initial with CONNECTION_CLOSE (CONNECTION_REFUSED) answering up to 3 of the connection's Initials, under the header it sent, none under write pressure (`udp_relay.py:827-855`). It works only while the connection is still in its handshake, which a waiting connection always is.

| Situation | Client sees | Counted (`reason`) | Failure log |
|---|---|---|---|
| No connector that takes UDP lets the site through (filters, or reservations with the site) | refused at once | `site`; its datagrams `domain` | no |
| The session is now held to a connector without UDP (a TCP request moved it) | refused at once | `held_without_udp` | no |
| Every proxy that could serve it quarantined | refused at once | `failed` | ALL_PROXIES_QUARANTINED, target `site:443` (Open decision 6) |
| Every connector that could serve it over its traffic limit | refused at once | `failed` | TRAFFIC_LIMIT_EXCEEDED, target `site:443` |
| Every exit avoided for the site | refused at once | `failed` | EXITS_AVOIDED, target `site:443` |
| No proxy for the place, or the pinned proxy cannot serve the site | refused at once | `failed` | NO_PROXY_AVAILABLE, the message naming the site |
| Route not done before the deadline (an on-demand group awaited, a slow Redis) | refused at once | `timeout` | UPSTREAM_TIMEOUT |
| Vendor relay setup failed: vendor refused, unreachable, timed out or garbled; location mismatch; HTTP/3 echo failed | every waiting connection refused at once | `failed` | once per vendor relay, target `udp`, kinds as today |
| Deadline passed while its vendor relay was still opening | refused at once | `timeout` | no (the vendor relay's outcome is logged when its setup ends) |
| The association already holds 4 vendor relays | refused at once | `relay_cap` | no |
| The gateway is at its socket cap | refused at once | `at_capacity`, warned | no |
| A later connection on a port whose vendor relay's row does not take its site | refused at once | `port_conflict` | no |
| Its vendor relay ended (traffic limit, connector without UDP, vendor closed) | its connections go silent | - | TRAFFIC_LIMIT_EXCEEDED for a limit, once per vendor relay |

Every refusal's CONNECTION_CLOSE carries one fixed reason, which replaces 7.1.0's blacklist text: "Refused by the proxy; use TCP" (`REASON`). `_no_proxy_message(udp=True)` names the site in the failure log, now that one is known.

## Changes by file

- `api/routing/snapshot.py`: `_takes_udp` drops `and not routing.domain_whitelist` and keeps `routing is not None`, since an unreadable routing config serves no named host (`snapshot.py:206-208`). Docstring reworded.
- `api/routing/router.py`: `has_udp_connector(project_id, location, target_host=None)`. With a site, it asks as the select does: the connectors reserving the country that let the site through (`_reserved_for` with the host), else all, for one that takes UDP and lets the site through. Without a site (the ASSOCIATE), any connector of the project that takes UDP, with no reservation test. `udp_domain_filter` goes. Docstrings of `select_proxy_for_project` (`udp`), `takes_udp` and `hold_session`, and the comment at 589-593, reworded.
- `api/core/udp_relay.py`: the classes in Seam and class shape. Constants `MAX_RELAYS = 4`, `WAIT_DATAGRAMS = 8`, `CONNECTION_WAIT_SECONDS = 4.0`. `DropReason` gains `waiting`, `unrouted` and `refused`; `domain` narrows to "no connector that takes UDP lets the site through". New `ConnectionRefusal` (`site`, `held_without_udp`, `failed`, `timeout`, `relay_cap`, `at_capacity`, `port_conflict`), counted by the gateway's UDP relay. `AssociationEnd` keeps `CLIENT_CLOSED` and `STOPPED`; new `RelayEnd` holds `VENDOR_CLOSED`, `NOT_ALLOWED` and `NO_UDP`. `_ClientSide` gates on the association running, not on a relay address. `_filter`, `_judge` and `_read_name` become one path per connection.
- `api/core/proxy_server.py`: `_associate` gains the two site-less checks before the bind and replies after it, then waits for the association's end and cancels and gathers its tasks. `_serve_association` and `_route_association` become `_route_connection(auth, target_host, answer, deadline)` and `_open_relay(auth, route, answer)`. `_AssociationRequest` becomes the per-association `AssociationRoutes`, delegating to them. New `_RelayRequest` is today's `_AssociationRequest` without the domain filter, plus `finish`. `_MAX_VERDICTS` and `ASSOCIATE_SETUP_SECONDS` go; `VENDOR_ASSOCIATE_RESERVE_SECONDS` is resized.
- `api/core/client_answer.py`: `StreamAnswer`, `QuicAnswer`. `api/tunnel/transparent.py`: `TunnelAnswer` extends `StreamAnswer`.
- `api/core/quic_refusal.py`: `REASON` becomes the generic text; `refusal()` is otherwise unchanged.
- `api/models/system.py`, `api/core/telemetry.py`, `api/roles/gateway.py`: below.
- `web/src/pages/ConnectorsPage.tsx`: `udpWhitelisted` and its warning go (752-753, 793); the HTTP/3 InfoTip (775) says both lists apply to each QUIC connection as to TCP.
- No migration, no setting, no API or MCP change.

## Metrics and logs

- `GatewaySnapshot` gains `udp_relays`, `udp_relay_setups`, `udp_relay_seconds` and `udp_connection_refused` (by reason). Prometheus: `gateway_udp_relays` (vendor relays open now), `gateway_udp_relay_setup_seconds` (count and sum, from a vendor relay's first connection to ready), `gateway_udp_connection_refused_total{reason}` (the reasons above). Its `timeout` reason counts the connections the 4 s deadline sent to TCP, the first risk below. `gateway_udp_dropped_total` gains `waiting`, `unrouted` and `refused`.
- Meanings that shift: `gateway_udp_associate_seconds` is admission and bind only; `gateway_h3_echo_total` counts vendor relay checks. At the socket cap a new QUIC connection now counts under `gateway_udp_connection_refused_total{reason="at_capacity"}`, not as a drop.
- Failure log: routing misses that are logged carry method `UDP ASSOCIATE` and target `site:443`, so they fold per site as a CONNECT's do; vendor relay failures keep target `udp`.

## Tests

The relay and association tests at every level send plain bytes today (`b"initial"`, `b"x"`, `b"quic initial"`, `b"ping"`). On a port with no vendor relay those are now dropped as `unrouted`, so their harnesses move to real aioquic Initials, as `_client()` in `tests/core/test_udp_relay.py` already makes.

Unit:
- `tests/routing/test_udp.py`: a whitelist connector takes UDP (the whitelist case of `test_a_domain_whitelist_takes_none` flips; its unreadable case stays); a listed site routes to it and an unlisted one does not; a blacklisted site goes to another connector that takes UDP; an unreadable routing config takes none; `has_udp_connector` without a site ignores reservations, with a site applies them; the `udp_domain_filter` tests go; a select for a site the bound connector blocks moves the binding among UDP connectors; a session held to a connector without UDP is refused and its binding untouched.
- `tests/core/test_quic_refusal.py`: unchanged; it reads `REASON`.
- `tests/core/test_client_answer.py` (new): `QuicAnswer` refuses the connections it stands for; `StreamAnswer` subclasses unchanged.
- `tests/core/test_udp_relay.py`: the harness gets a fake `AssociationRoutes` (keyed routes, vendor relays with fake vendors) and real Initials. 12 of its 15 classes change: TestRelaying, TestDrops, TestUpstreamSockets, TestSocketCount, TestSocketCap, TestMetering, TestSiteNames, TestConnectionCounts, TestDomainBlacklist, TestRefusingBlacklistedConnections, TestConnectionsSharingASocket, TestEnding. New cases:
  - Routing: a header name routes at once and an IP header after the name read; an unknown name routes by the IP; one route per port's first connection; one vendor relay per key; a second key gets its own vendor relay; a client without `-sessid-` reuses its row's vendor relay.
  - Waiting: datagrams kept in order, the eighth kept and the ninth dropped, released when ready, refused on failure and at the deadline (`timeout`); a vendor relay whose setup outlives its waiting connections closes with no completion.
  - Ports: short headers follow their port's vendor relay; a datagram with no opening packet on an unbound port, an unknown QUIC version among them, is dropped as `unrouted`; a later connection on a bound port joins when the row takes its site and is refused as `port_conflict` otherwise; a Retry under a random strategy keeps its port's vendor relay.
  - Ends and caps: a failed vendor relay leaves the map and the next connection tries the vendor again; vendor EOF, a refused flush and a connector without UDP each end one vendor relay while the others go on; association close cancels its tasks and completes each vendor relay once; the relay cap refuses at once; the socket cap refuses before the route; a seventeenth port with only waiting connections evicts the least recently used with its route tasks; a ninth connection on a port evicts one and cancels its route task.
  - Counts: counts reach each vendor relay's meter; the sweep holds only the latest vendor relay.
- `tests/core/test_proxy_server_socks5.py`: TestAssociate, TestAssociationSites, TestAssociateRefusals, TestAssociateCheckedOverHttp3 and TestAssociationEnds change, their payloads to real Initials. Cases: the reply after admission; the ASSOCIATE-level refusals (a whitelist-only project now accepted, and one whose reserving connectors take no UDP); per connection, the counted-only misses and the logged ones with target `site:443`; vendor relay failures logged once with target `udp`; the check per vendor relay on both paths; a tag note per vendor relay; one completion per vendor relay; a traffic limit ending one vendor relay; the proxy server's stop with one vendor relay opening and one live gives one completion each, published before stop returns.
- `tests/core/test_telemetry.py`; `tests/roles/test_gateway.py` where the snapshot is assembled.

End to end, on `start_all_in_one` and `start_split`:
- `tests/e2e/harness.py`: `UdpClient` sends real QUIC Initials and gains a reader for the instant refusal.
- `tests/e2e/test_udp_relay.py`: all five association tests change. The vendor-refusal test now expects a success reply and a refused QUIC connection (Open decision 1 (a)). The traffic-cap test now expects one vendor relay to end while the association goes on, and the next connection on that connector refused (Open decision 7). New: A (whitelist) and B with the same `-sessid-` as a TCP CONNECT: a Google datagram reaches the vendor with the TCP request's username; example.com only through B; a whitelist-only project: a listed site over HTTP/3, another refused at once and its TCP CONNECT answered 502; C (blacklist) and B: the blacklisted site through B; two vendor relays in one association give two vendor associations, each with its username, and two requests in project totals; a traffic limit on one connector ends its vendor relay only.
- `tests/e2e/test_proxy_protocol.py`: its association test sends a real Initial.
- `tests/e2e/test_udp_relay_h3.py`: the HTTP/3 echo per vendor relay: a second vendor relay on another row pays its own check, a second connection on the same session pays none; an echo that gets no answer refuses the connection, not the association.

Manual: the connector form on desktop and at phone size (touch).

## Docs and UI copy

Public pages, behaviour only:
- `docs/connecting.md`: "A connector that takes UDP" loses its whitelist clause (169). Step 3 of "What a client sends": the reply comes after admission, and each QUIC connection is then routed like a CONNECT to its site; a new connector or vendor session costs its first connection a short wait. "One exit for TCP and UDP": per connection, a session moving as for TCP. "What applies": refusals per connection, at once, so the client uses TCP; which are logged; each vendor relay is one request; an association may hold up to 4 vendor relays; one client socket goes through one vendor relay. The end causes (201): a vendor relay ending ends its own connections. The reply-code table loses the per-connection rows.
- `docs/domain-filtering.md`, HTTP/3 section (25-29) rewritten: both lists apply to each QUIC connection as to a TCP request; a site one connector blocks goes over HTTP/3 through another that allows it; refused at once only when no connector that takes UDP allows it; a name that stays unknown is filtered as its IP.
- `docs/providers.md` (245, 263), `docs/routing-strategies.md` (137-146), `docs/api.md` (786): the whitelist rule goes; exit reputation now steers each connection.
- `docs/exit-reputation.md` (259-265): avoid steers HTTP/3 per connection; a tag note per vendor relay.
- `docs/location-routing.md` (188-206), `docs/ip-attribution.md` (250, 320, 324): checked per vendor relay, a refusal refusing its waiting connections.
- `docs/traffic-limits.md` (35): a vendor relay is one request; the interrupt action ends that vendor relay; when every connector that could serve a QUIC connection is blocked, that connection is refused at once, where reply `0x02` was.
- `docs/rate-limiting.md` (24): a vendor relay is one request; when every proxy that could serve a QUIC connection is resting, that connection is refused at once, where reply `0x01` was.
- `docs/metrics.md`: the new families and reasons, the shifted meanings, the counting unit. The sentences at 42 and 207 rewritten: no 8-second setup any more; only admission refusals come before the reply; route and vendor relay failures are per connection.
- `docs/architecture.md` (156, 449), `docs/kubernetes.md` (229-231), `docs/deployment.md` (313-315): upstream sockets per client port as before, still at most 16 per association; up to 4 vendor connections per association; at the socket cap a new QUIC connection is refused at once, where it was dropped.
- UI: `ConnectorsPage.tsx` as above, checked on desktop and at phone size.
- Release note through `./scripts/release.sh`, which Ivan runs.

## Rollout

- A minor release after 7.1.x, once a production install proves HTTP/3. No migration and no setting. Rolling back to 7.1.x is safe both ways.
- There is no switch, so an install that deploys each release automatically gets per-connection routing on all its HTTP/3 traffic at once (Open decision 11).
- Release note line: "HTTP/3 follows domain whitelists and blacklists as TCP does. Each QUIC connection is routed on its own, so a connector with a whitelist carries HTTP/3 for the sites it lists, and a site one connector blocks goes over HTTP/3 through another that allows it."
- Fall back: roll back to 7.1.x, or turn `udp_enabled` off on the connectors (MCP `octoprox_set_connector` or the HTTP/3 switch) or remove `udp` from the provider YAML: new connections are then refused and live vendor relays end within about 5 s.

**Effects on existing HTTP/3 traffic.**
- Without domain filters, an association whose session TCP bound before it associated opens one vendor relay, on the row 7.1.0 would have picked: the bound row wins.
- The ASSOCIATE reply comes sooner, and the association's first QUIC connection waits for the vendor relay instead. The total to the first answer is about the same, but the wait now runs inside the client's QUIC handshake (5 s by default in quic-go, *unverified* for its forks) instead of whatever budget the client gives its ASSOCIATE. Open decision 1 and step 0.
- A client that sends IPs in the header now waits, on each connection, for its ClientHello to be read (its first one or two datagrams, back to back; at most 50 ms) and for one route before its first datagram leaves. In 7.1.0 such a connection waited only on a connector with a blacklist.
- A vendor refusal or a failed check becomes a refused QUIC connection rather than a non-zero ASSOCIATE reply. A client that falls back to HTTP/2 after either failure now meets it on its first request rather than at setup, and retries that request over HTTP/2.
- Exit reputation now steers HTTP/3 per connection (Open decision 4). On a project that runs Avoid, how often a session is held to a row avoided for a site is *unverified*; step 0 reads the settings of the projects that carry HTTP/3.
- Request counts stay the same with one vendor relay per association, since vendor relays do not end for idleness.
- Watch on the first deployment: `gateway_udp_connection_refused_total{reason}` (`timeout` above all), `gateway_udp_relays`, `gateway_udp_relay_setup_seconds`, `gateway_udp_dropped_total{waiting,unrouted,refused}`, UDP ASSOCIATE entries on the Failures page, and the clients' HTTP/3 share.

## Risks and costs

- **The setup wait moves into the handshake.** A new vendor relay's first connection waits for the route, the vendor association (about four round trips: TCP connect, greeting, credentials, ASSOCIATE) and, where the project checks location, the echo. Past 4 s it is refused to TCP. In 7.1.0 that wait came before the reply, with 8 s, so setups between about 4 and 8 s that succeed today would fall back (Open decision 1, step 0). `gateway_udp_connection_refused_total{reason="timeout"}` counts them after rollout.
- **More vendor control connections.** Up to 4 per association instead of 1, outside the UDP socket cap, against vendor connection limits nobody knows. An association with one session bound by TCP and no domain filters keeps one.
- **More state per association.** Ports with their connections, up to 4 vendor relays with their meters, and a task per connection being routed. Bounded: at most 16 ports with state (least recently used out, now counted from a port's first datagram), 8 connections per port, so at most 128 route tasks, 4 vendor relays and 8 waiting datagrams per connection. The per-association name verdict cache goes with the per-connection route.
- **Silent ends.** A vendor relay that ends cannot close its answered connections; they go silent until the client's idle timeout (Open decision 7).
- **Binding flips.** A QUIC connection to a site the session's connector blocks moves the session, and its TCP exit, as a TCP request does, among connectors that take UDP (Open decision 2). Projects whose sessions bounce between filtered connectors bounce on HTTP/3 too.
- **Stale bindings across gateways (in 7.1.0 already).** The association's sweep keeps its local binding alive and rewrites Redis every 150 s, and a TCP move made on another gateway is never seen there (`sticky.py:147-171, 216-234`). Per-connection routing reads that local binding, so new QUIC connections can stay on the old row after TCP moved. Out of scope; it deserves its own fix.
- **Exit reputation on HTTP/3.** Avoided rows, reputation weights and the held-session avoid refusal now apply per connection (Open decision 4); the docs said they did not.
- **Unknown names.** Routing them by the header IP refuses unreadable connections on whitelist-only setups, which then use TCP. A client using ECH would be routed by its outer name, where its TCP CONNECT names the real host (rare for scraper clients, *unverified*).
- **Other QUIC versions.** A client on a version other than v1 or v2, or with a header name and no readable Initial, passed in 7.1.0. Now its datagrams are dropped on a port with no vendor relay, with no refusal, so it waits out its handshake timeout before using TCP.
- **Shared sockets.** A client running several QUIC connections over one socket gets HTTP/3 only for those its port's vendor relay's row takes; the rest are refused and use TCP (Open decision 10). That is what 7.1.0 does for blacklisted sites on a shared socket. A client that reuses a socket for a new connection after its vendor relay ended may carry the old connection's packets on the new vendor relay; QUIC servers treat that as a path change. Best effort, like 7.1.0's per-socket rules.
- **Counts.** An association that spans vendor relays counts one request per vendor relay.
- **CPU.** One select per new QUIC connection on an unbound port, as for a CONNECT, one pinned select per later one, and one more HTTP/3 echo per new vendor relay where checks run.
- **Docs churn.** About 14 public pages and the connector form.

## Open decisions

1. **When the ASSOCIATE replies.** (a) Right after admission and the bind; every vendor relay opens for its first connection. (b) As (a), but when the association has a pinned row, or a sticky session's held row, whose connector takes UDP and has no domain filter, that row's vendor relay opens before the reply, within today's 8 s, through the same setup. If it fails, the reply is still success and each connection routes on its own. (c) Today's site-less pick before the reply. Trade-off: (a) is one path; its first connection's wait must fit about 4 s inside the client's handshake, and vendor and check failures stop being SOCKS5 codes. (b) gives sessions bound by TCP on rows without filters today's 8 s budget, so the first connection usually finds the vendor relay ready. It keeps no SOCKS5 failure codes, pays a vendor association that goes unused when a site's exit reputation routes elsewhere, and replies at two different times, for up to 1 day more. (c) ignores filters: it can bind an unbound session to a whitelist connector, which its next unlisted TCP site then moves off again. **Recommend (a)**, unless step 0 shows more than about 1% of a production install's setups past 3 s; then (b).
2. **"As TCP would choose" under sticky.** (a) The TCP select limited to connectors that take UDP: a move or a first placement lands on one of them and TCP follows, as 7.1.0 already does for an unbound session. (b) One rule: route as TCP does (`udp=False`), writing the binding exactly as TCP's select does, then carry the connection over HTTP/3 only if the chosen connector takes UDP (`Router.takes_udp`, `router.py:432-435`), else refuse at once. The write is harmless: on refusal the client sends the same site over TCP straight away, and that request makes the same select. (b) needs no strategy code and settles Open decision 3, since a session held to a connector without UDP is one case of the rule. Trade-off: (a) never refuses a site some connector taking UDP allows, but can move or place a session where TCP alone would not have. (b) keeps one exit per session and site exactly and never moves a session for UDP, but refuses more on projects that mix UDP and non-UDP connectors under non-sticky strategies, and places an unbound session as TCP would, so a site a UDP connector allows can still be refused (it bends the Goal's last line). **Recommend (a)** with 3 (a); (b) costs no more.
3. **A session held to a connector without UDP.** (a) Refused, whatever the site: at the ASSOCIATE, as in 7.1.0, and per connection when a TCP request moved it there later. (b) Per connection, refused only when the held row lets the site through; otherwise routed, moving the session among connectors that take UDP. Trade-off: (a) changes nothing, and the client's TCP request for that site makes exactly the move TCP would make; (b) gives HTTP/3 to sites the held connector blocks, but moves sessions from the UDP side. **Recommend (a).** Under 2 (b) this decision falls away.
4. **What a site brings into UDP routing.** With a site, the select also applies exit reputation (avoided rows, reputation weights, the avoid refusal of a held session) and host-scoped reservations. (a) Take them, as TCP does. (b) Pass the site to the domain filters only, behind a new flag. Trade-off: (a) is "as TCP would choose" and needs no code, but changes documented behaviour and can refuse sessions held to avoided rows; (b) keeps 7.1.0's reputation behaviour at the cost of a second routing mode. **Recommend (a).**
5. **Connections whose name stays unknown.** (a) Routed by the header's IP, as TCP routes a CONNECT to an IP: a whitelist refuses it unless it lists the IP. (b) Let through any connector without a whitelist, as 7.1.0's blacklist lets an unknown name through. Trade-off: (a) is TCP's rule and closes 7.1.0's small gap (an unknown name passed even a blacklist listing its IP), but on whitelist-only setups unreadable connections use TCP; (b) keeps those on HTTP/3 but is a second rule. **Recommend (a).**
6. **Which per-connection refusals are logged.** (a) As an ASSOCIATE's are today: the by-design ones (no connector that takes UDP allows the site; held without UDP; a port conflict) counted only; quarantine, traffic limit, exits avoided, no proxy and a route timeout logged with target `site:443`; vendor relay failures logged once per vendor relay with target `udp`. (b) Every routing miss counted only; vendor relay failures logged. Trade-off: (a) keeps 7.1.0's visibility, but a refused connection whose TCP fallback misses too leaves two entries (methods `UDP ASSOCIATE` and `CONNECT`); (b) keeps the Failures page to vendor and check problems, but a miss TCP then serves shows only in a counter. **Recommend (a).** A client that stays on HTTP/2 after its first refusal keeps the volume at today's.
7. **A vendor relay that ends.** (a) Only that vendor relay and its connections end; the association and its other vendor relays go on, as an interrupted connector's TCP transfers end while others go on. (b) The whole association ends, as in 7.1.0, so the client sees its control connection close. Trade-off: (a) keeps healthy connections on other vendor relays, but the ended one's connections go silent until the client's idle timeout; (b) gives a clear signal, but ends healthy connections too. A client that falls back to HTTP/2 after a failure ends up there either way. **Recommend (a).**
8. **What counts as a request.** (a) Each vendor relay is one request: latency its setup, one in-flight count while open, completed on close; each QUIC connection one request on its host row, as today. (b) The association stays one request in project totals, with per-vendor-relay connector and proxy counts through a new path. Trade-off: (a) reuses everything, and an association that spans vendor relays counts more than once; (b) keeps today's totals for a new completion path. **Recommend (a).**
9. **Vendor relays for clients without `-sessid-` and strategies without session memory.** (a) A client without `-sessid-` gets one vendor session per row for the association's life (7.1.0's one render, per row). Strategies without session memory pick per port's first connection, as for TCP; each new row is a new vendor relay, up to the cap, and past it the connection goes to TCP. (b) As (a), but strategies without session memory reuse any open vendor relay on the connector they picked. Trade-off: (a) is TCP's choice; pooled session slots under a non-sticky strategy then open a vendor relay per pick (no current user); (b) keeps vendor relays few there but bends per-request picks inside a connector. **Recommend (a).**
10. **Several QUIC connections on one client socket.** (a) Flows per client port and header address: a later connection on a flow is refused when it routes to another vendor relay; connections to other addresses on the same port route on their own. (b) Learn server connection IDs from the vendor's replies to tell connections apart. (c) Each port binds to the vendor relay of its first routed connection; a later connection on it joins when that row takes its site (the select pinned to the row), else it is refused (`port_conflict`). Trade-off: (c) keeps 7.1.0's upstream socket per port, the meaning of `MAX_UPSTREAMS` and connections inside `_Upstream`, and a Retry or a ClientHello sent again stays on its vendor relay, which its token needs. A client sharing one socket then gets HTTP/3 only for connections that row takes, as 7.1.0 refuses blacklisted sites on a shared socket, and later connections on a port skip a per-request strategy's pick. (a) gives such a client HTTP/3 to other addresses through other vendor relays, for a second map beside the connection map, upstream sockets per port and vendor relay, and a Retry rule of its own (up to 1 day more). (b) changes the receive path and still fails when a server rotates IDs inside encrypted frames (up to 3 days more, rough). A client that opens a fresh socket per QUIC connection is not affected. **Recommend (c)**, unless a known client runs several QUIC connections over one socket.
11. **How a large install stages the release.** Octoprox has no switch for this change, so the stage lives in the install. (a) The operator turns HTTP/3 on in the clients of one deployment only for the staging window (client config, no Octoprox code); the rest stays on TCP and is not touched by this change, so automatic deploys can run. (b) Deploy by hand at a watched time; it still reaches all the install's HTTP/3 traffic at once. (c) Let it roll everywhere, with turning `udp_enabled` off on the connectors as the fast fallback. Trade-off: (a) is a real one-deployment stage, but pauses HTTP/3's gains elsewhere for about 1.5 days plus the watch; (b) only picks the hour; (c) costs nothing and risks all the install's HTTP/3 until someone reacts, falling back to HTTP/2, not to failure. **Recommend (a).**

Smaller choices this plan takes: `MAX_RELAYS` 4, `WAIT_DATAGRAMS` 8, `CONNECTION_WAIT_SECONDS` 4 s (each connection's deadline and each vendor relay's budget) and the vendor reserve as constants sized in step 0; a failed vendor relay is not remembered, so the next connection routed to it tries the vendor again, as a CONNECT does (the failure log folds repeats, and a client that stays on HTTP/2 after a refusal meets at most one per session); vendor relays live until their association ends, as 7.1.0's one vendor association does; the vendor relay key as the route rendered it (row and vendor username); only the latest vendor relay's binding held on the sweep; unknown names still counted under `(http/3)`; generation moves followed by new vendor relays only; one fixed refusal text; no switch and no per-project opt-in.

## Size

Upper range, focused agent work including tests and one review round:

| Step | What | Size |
|---|---|---|
| 0 | Checks first: time 200 ASSOCIATEs per production project that carries HTTP/3, from a gateway pod (p50, p95, p99, share past 3 s; `gateway_udp_associate_seconds` has only a count and a sum); read the default handshake idle timeout of the quic-go forks clients pin; read those projects' domain filters, exit reputation and `location_session_move` (MCP) | 1 day |
| 1 | Routing: `_takes_udp`, `has_udp_connector` with a site and without reservations at the ASSOCIATE, `udp_domain_filter` gone; tests | 1 day |
| 2 | `StreamAnswer`, `QuicAnswer`, the new refusal text; tests | 1 day |
| 3 | Relay core: association and vendor relay split, ports bound to vendor relays, the wait and its deadline, route and vendor relay tasks owned, cancelled and gathered, the vendor relay map, counts per vendor relay, vendor relay ends, the sweep, the caps and port bounds, refusal counters; the harness moved to real Initials, 12 of 15 classes in `test_udp_relay.py` rewritten, the new cases added | 6 days |
| 4 | Gateway: the ASSOCIATE and its end, `_route_connection` and its classification, `_open_relay` with both check paths, `_RelayRequest` and completion, failure-log targets, tag notes; five classes of `test_proxy_server_socks5.py` and the stop case | 4.5 days |
| 5 | Telemetry | 0.5 day |
| 6 | e2e on both layouts: `UdpClient` with real Initials and a refusal reader, the five association tests and `test_proxy_protocol.py` reworked, then whitelist, blacklist, whitelist-only, two vendor relays, a traffic limit on one, the HTTP/3 echo per vendor relay | 4 days |
| 7 | Docs (about 14 pages), the connector form with phone checks, release note text | 2 days |
| 8 | Staging on a production install as Open decision 11 settles: setup times, refusal reasons, vendor relays per association, file descriptors | 1.5 days |
| 9 | Review round and its fixes | 2 days |

Total: up to 24 days, about 5 weeks, plus about a week of watching on a production install. Open decision 1 (b) adds up to 1 day; 10 (a) up to 1; 10 (b) up to 3 (rough); 2 (b) adds none.

This is above the 2 weeks Ivan was told, which came before the code reading. The reading added three things. Packets without an opening connection ID must still find their vendor relay, so each port binds to one; that keeps 7.1.0's upstream socket per port, which costs less than flows would. Routing and vendor relay setup are async, so each new connection and each vendor relay needs a task the association owns, cancels and awaits. Metering, completion, the check and the failure log move from the association to each vendor relay, which rewrites most of the association tests; and since a datagram that opens no connection is no longer relayed on an unbound port, those tests move from plain bytes to real QUIC Initials at every level.

## Out of scope

- Fixing stale sticky bindings across gateways (in 7.1.0 already; its own fix).
- A client source port that carries only short headers (the client's address changed); learning server connection IDs (Open decision 10 (b)).
- CONNECT-UDP (PLAN-connect-udp.md), exit headers on UDP, Connect page changes.
- A switch to turn per-connection routing off, or a per-project opt-in.
- Hosts page rows by IP for connections whose name stays unknown.
- Health checks of the UDP path.
- Client changes (handling ATYP 3 replies, watching the control connection).

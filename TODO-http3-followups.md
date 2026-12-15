# HTTP/3 (UDP) - Tracked Follow-ups

Items left over from the 7.1.0 HTTP/3 build (SOCKS5 UDP ASSOCIATE through the
gateway's UDP relay, and PROXY protocol on the proxy port). None blocks the
release. Bigger pieces have their own plans: `PLAN-connect-udp.md` (CONNECT-UDP)
and `PLAN-quic-routing.md` (route each QUIC connection by its site).

## Linux-host check of the cluster compose

Run once, if it was not done before the release: the role cluster on a Linux
Docker host with the relay on, reached from another machine. Check plain HTTP
through 8080, gateway logs naming the real client (the PROXY protocol header
from nginx), and an HTTP/3 request over SOCKS5 UDP through each gateway's own
port range. Docker Desktop on a Mac cannot show this, because it does not keep
client addresses. The same run settles which source address Docker hands the
gateways for remote and same-host clients.

## Connect page: SOCKS5 and HTTP/3

The Connect page builds `http://` URLs only. Add `socks5h://` URLs and a mark
for routes whose connectors take HTTP/3, so users can find the UDP path without
the docs. If CONNECT-UDP is built, the page offers it too.

## Health checks of the UDP path

Connectors with the HTTP/3 switch on get no UDP health check: vendor UDP
failures show on the Failures page and in Needs attention. A check could run a
SOCKS5 greeting, auth and UDP ASSOCIATE (no QUIC) against the vendor's UDP port.
Dynamic connectors have no health checks today, so this needs a home first.
Size: up to a day.

## Other vendors' UDP

Only Plainproxies has been checked: it relays UDP on its SOCKS5 port in the same
session as TCP, and refused UDP on US exits in October 2026 (later results
differ). Unchecked: Geonode (documents port 12000 and `-requireUdp-true`;
whether the suffix makes a different vendor session than the TCP username), and
the per-GB vendors (whether they relay UDP at all, and whether QUIC bytes are
billed as TCP bytes are). Check each before documenting it as supported.

## Real clients and the QUIC refusal

The instant refusal of a blacklisted QUIC connection (CONNECTION_CLOSE with
CONNECTION_REFUSED) is tested with aioquic only. Check quic-go and Chrome fall
back to TCP at once on it before relying on it for a connector with a domain
blacklist. The refusal comes back under the header the client sent, so a
client that sends names (ATYP 3) but ignores replies carrying one never sees
it and waits out its handshake timeout.

## Retry a refused vendor association

If the first real runs show Plainproxies refusing a UDP association while the
same session holds a TCP connection, retry the vendor's reply `0x01` once inside
the 8 s setup budget. Measure first; build only if refusals pass a few percent.

## Site names in the HTTP/3 location check

The gateway's relay looks each site name in a client's UDP header up once,
near the exit, and pins it to one address, because some vendors look a name up
again for every datagram. The gateway's own HTTP/3 location check
(`api/geo/relay_echo.py`) still names the echo's host in its headers, so an
echo whose host has several addresses (a load balancer with an address per
zone, for one) could see its check spread over them and fail. Pin it the same
way, or document that the HTTP/3 echo's host should have one address.

## Association idle timeout

An association with no datagrams lives until its client closes the TCP
connection; only its upstream sockets idle out (120 s). Clients should close
associations they no longer use. Revisit an idle end if associations pile up.

## Relay capacity

Every datagram is a Python callback (about 7.6 us per 1300 B datagram measured
on Apple silicon, against about 1.2 us per 1300 B on the TCP relay). If gateway
CPU becomes the limit, measure the real `UdpAssociation` on the target hardware
first; a second relay process per pod (`SO_REUSEPORT`) or a native relay are the
options after that.

## Best-effort blacklist gaps (accepted)

The blacklist decides per QUIC connection by the name in the SOCKS5 header or
the one read from the QUIC handshake. A connection whose name cannot be read
(ECH, a ClientHello spread past the hold of 4 packets or 50 ms, an unknown QUIC
version) is let through, and a blacklist edit applies to new QUIC connections
only. Accepted for 7.1.0; `PLAN-quic-routing.md` changes how lists apply.

## InfoTip tap target

The shared InfoTip icon (`web/src/components/ui/InfoTip.tsx`) has a tap target
of about 18x18 px, under the 44 px guideline for phones.

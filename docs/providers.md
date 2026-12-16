---
layout: docs
title: "Proxy Providers and the Provider SDK"
nav_id: providers
description: "Add any proxy vendor to Octoprox as a declarative YAML descriptor from the admin UI, a mounted file or a Python plugin, with no provider class to write."
---

# Proxy Providers & the Provider SDK

<p class="subtitle">Add any proxy vendor to Octoprox as a declarative descriptor - from the admin UI, a mounted YAML file, or a Python plugin.</p>

## Overview

A **provider** is anything a credential's `type` can point at. Octoprox ships four code-implemented providers (a static proxy list and the AWS, GCP and Azure cloud providers) and a set of **descriptor** providers. A descriptor is data, not code: it declares which fields a credential and a connector need, how those fields turn into proxy endpoints, and which vendor API calls discover options (zones, entry nodes, sub-users) or validate a credential.

Because most residential and datacenter vendors expose the same shape - a gateway host, a username or password with encoded targeting parameters, and a REST API for account management - one engine executes every descriptor. Adding a vendor means writing a descriptor, not a provider class.

### Shipped descriptors

| Provider | Proxy types | Vendor API used for |
|----------|-------------|---------------------|
| **Oxylabs** | residential, mobile (sessions); ISP, dedicated ISP, datacenter, dedicated datacenter (sequential gateway ports with IP discovery) | - |
| **Bright Data** | residential, mobile (global sessions); ISP, datacenter (exit IPs pinned per slot) | zone discovery with passwords and owned IPs, credential validation |
| **Decodo** *(beta)* | residential, mobile (sessions); ISP, datacenter (sticky gateway ports 10001+ with IP discovery, pay-per-GB and pay-per-IP plans) | optional API key validation |
| **Webshare** *(beta)* | proxy list (mirrors the account's list, direct or backbone) | proxy list, credential validation |
| **IPRoyal** *(beta)* | residential (sessions, parameters in the password). ISP, datacenter and mobile orders are delivered as per-order IP lists whose API shape is undocumented; import them with the static provider | entry-node discovery, optional token validation |
| **NetNut** *(beta)* | residential, static residential (ISP), mobile, datacenter (sessions; product token in the username) | - |

> **Licensing:** the engine, the SDK and the UI are Apache 2.0. The shipped descriptor files in `api/providers/builtin/` are proprietary (all rights reserved) and may only be used as part of an Octoprox installation; see the `LICENSE` file in that directory. Descriptors you author yourself are your own.

Beta descriptors follow the vendor's public documentation but have not yet been exercised against a live account. Existing Oxylabs and Bright Data credentials, connectors and proxies created before the SDK are adopted in place: the built-in descriptors keep the same `type` ids and config keys.

## Adding a provider from the UI

Admins open **Administration → Providers**. Shipped providers are read-only; any of them can be exported as YAML or duplicated as a starting point. Every descriptor provider, shipped or custom, has a **Test** tab where it can be tried with throwaway credentials before any credential or connector exists.

1. **General** - id (becomes the credential type), name, description, documentation link, logo, and an optional dark mode logo (without one, dark mode shows the logo).
2. **Credential fields** - what a user enters once per account. Mark API keys and passwords as *secret* so they are never written into proxy rows.
3. **Connector fields** - per-connector settings such as proxy counts, countries or zones. Fields can be shown conditionally (`show_when`) and selects can load their options from the vendor API.
4. **Proxy types** - one entry per product line, each with a *mode* (see below), gateway host and port, and username/password templates.
5. **Discovery** - credential validation, options sources and two-step auth flows, all expressed as HTTP calls with JMESPath extraction.
6. **Test** - try the descriptor with throwaway config before saving. The credential and connector forms behave as they will for users: dropdowns load from the vendor, selecting a zone fills the dependent fields, and dependent dropdowns wait for their inputs. *Request through a proxy* validates the credential, builds one proxy endpoint exactly as a connector would (session id, IP discovery or vendor list included) and fetches a URL through it, reporting the status, latency and exit IP. The other actions exercise the vendor API: credential validation, options sources and the proxy list. Requests are shown with secrets redacted and nothing is persisted; the draft stays invisible to other users until it is saved.
7. **YAML** - preview the normalised document, paste one to import, or export it.

Saving asks you to confirm the vendor hosts that will receive credential material. Changes take effect at once on the api that saved them and within moments everywhere else: the gateways receive the descriptor in the routing feed, and the other api and worker processes read it again as soon as its change reaches them on the change stream. Each create, import, edit (enabling and disabling included) and delete is recorded in the [audit log]({{ site.baseurl }}/audit-log) with who made it, the fields it changed and the vendor hosts it added or removed; a custom provider's **History** tab lists them. A connector whose provider is disabled, or removed from the providers directory, is left out of routing until the provider is back; the controller logs `Connector left out of the feed: its provider is gone` for it.

### Security model

A descriptor tells Octoprox to send credentials to a URL, so descriptors are treated as sensitive configuration:

- Only **admins** can create, edit, import or delete descriptors. Editors use them; viewers see them.
- Vendor calls are **HTTPS only** and every hostname is resolved and checked against private, loopback, link-local and cloud-metadata ranges before connecting. The connection is pinned to the vetted address. Redirects are not followed and pagination may not leave the original host. The test request through a proxy applies the same checks to the gateway host and to the URL it fetches.
- Templates are plain `{placeholder}` substitution; extraction is JMESPath. Neither can reach anything outside the values Octoprox explicitly provides.
- Every egress host must be **confirmed** on save, and again whenever a new host is added. The credential form shows users where their secret is sent.
- Every change is **recorded** in the [audit log]({{ site.baseurl }}/audit-log) with the admin who made it, the fields it changed and the hosts it added or removed. The provider's History tab shows it to admins; a logo is recorded only as set, changed or removed.
- Python is never accepted from the UI. Providers that genuinely need code are installed by the operator (see below).

Response size and time limits are operator settings (`provider_http_max_response_bytes`, default 50 MB, `0` disables; `provider_http_timeout_seconds`, default 60).

### Backups

Admin-authored descriptors are part of the **Backup & Migration** export and are restored by a replace-import, taking effect at once on the api that imported them and within moments on every other process. Their history travels in the backup's audit log, which a restore adds to the install's own (see [Audit Log]({{ site.baseurl }}/audit-log#backups)). Shipped descriptors, mounted YAML files and Python plugins are part of the deployment, not the database, and are not included.

## Operator-installed providers

Two more tiers exist for operators who deploy Octoprox:

- **Mounted YAML** - set `OCTOPROX_PROVIDERS_DIR` (or `providers.dir` in the YAML config) to a directory of descriptor files. They are loaded when a process starts, appear in the catalog as source `file`, and are read-only in the UI. In a cluster, mount the same directory on every api, gateway, controller and worker: each loads its own copy, and the feed carries only admin-authored descriptors.
- **Python entry points** - a package can register providers under the `octoprox.providers` entry-point group. An entry point may resolve to a `ProviderDescriptor`, a descriptor dict, a path to a YAML file, or a class implementing the `SyncableProvider` protocol with a `descriptor` attribute (for vendors that need code, e.g. signed requests). Plugins run in-process with full trust; install only what you would install as part of the image, and install the same plugins in the image every role runs.

```toml
[project.entry-points."octoprox.providers"]
acme = "acme_octoprox:AcmeProvider"
```

## Descriptor reference

A descriptor is a YAML (or JSON) document. Export any shipped provider for a complete example; the Bright Data descriptor exercises almost every feature.

```yaml
id: acme                      # lowercase letters, digits, - and _; becomes the credential type
name: Acme Proxies
description: Residential proxies
docs_url: https://docs.acme.example
logo: data:image/svg+xml;base64,...        # SVG or PNG data URI, under 200 KB
logo_dark: data:image/svg+xml;base64,...   # optional, for dark mode; unset: logo
beta: false

credential_fields:
  - key: api_key
    label: API key
    type: password
    secret: true
    required: true
  - key: username
    label: Proxy username
    required: true
  - key: password
    label: Proxy password
    type: password
    secret: true
    required: true

connector_fields:
  - key: num_proxies
    label: Number of proxies
    type: number
    required: true
    default: 1
    min: 1
    max: 1000
  - key: country_code
    label: Country
    type: select
    options_preset: countries   # built-in country list
  - key: region
    label: Region
    type: select
    options_from: regions       # dynamic, see options below
    fill: { region_password: password }   # copy option extras into other fields
    show_when: { field: credential.api_key }
  - key: region_password
    label: Region password
    type: password
    secret: true
    readonly: true                # set by the region's fill, not typed

proxy_types:
  - key: residential
    label: Residential
    mode: session
    host: gw.acme.example
    port: 9000
    protocol: http
    username:
      separator: "-"
      parts:
        - text: "{credential.username}"
        - text: "cc-{geo.country|lower}"          # the country this slot or request targets
          when: { field: geo.country }             # or a list: every condition must hold
        - text: "city-{geo.city}"                  # dynamic sessions: what a -city- request asked for
          when: { field: geo.city }
        - text: "sid-{session_id}"
    password: "{credential.password}"
    tags: [acme, residential]
    metadata:
      country_code: "{geo.country}"

validation:
  call:
    url: https://api.acme.example/me
    headers: { Authorization: "Bearer {credential.api_key}" }
  success: "active"
  capture: { account_id: id }
  error_message: Invalid Acme API key

options:
  regions:
    call:
      url: https://api.acme.example/regions
      headers: { Authorization: "Bearer {credential.api_key}" }
    items: regions
    value: code
    label: name
    extra: { password: pass }
```

### Fields

| Key | Description |
|-----|-------------|
| `key`, `label`, `type` | `type` is one of `text`, `password`, `number`, `select`, `boolean`, `textarea`, `url`, `country`. |
| `help`, `details` | `help` is one short sentence shown under the control; `details` is a longer explanation shown behind an info icon next to the label. |
| `required`, `secret`, `readonly`, `default`, `placeholder`, `help` | Form behaviour. Secret values are stored on the credential/connector but only substituted into proxy credentials at request time. `readonly` fields are shown but not editable - use them for values derived from another field via `fill` (Bright Data's proxy type follows the zone). |
| `group` | Connector fields are grouped into tabs (`general` by default). |
| `options`, `options_preset`, `options_from` | Static options, the built-in `countries` list, or a named options source. `options_from_when` switches to the remote source only when a condition holds and falls back to the static list otherwise (Bright Data lists only the countries an ISP zone has IPs in, but the full list for residential zones). `empty_label` names the "no value" choice of an optional dynamic select. |
| `fill` | For remote selects: `{ target_field: option_extra }` copied when an option is chosen. |
| `min`, `max`, `max_from_option`, `pattern`, `transform` | Validation; `transform` is `upper`, `lower` or `strip`. `max_from_option` caps a number field with an extra carried by a sibling's selected option, first match wins (proxy count ≤ IPs in the selected country, else IPs in the zone). |
| `depends_on` | Computed when served: connector keys an options source reads, so the UI refetches options when they change. |
| `show_when` | Condition: `{ field: credential.proxy_type, in: [residential, mobile] }`, `equals`, or truthiness; `negate: true` inverts. |

### Templates

Templates appear in hosts, ports, usernames, passwords, metadata and every HTTP call. Placeholders: `{credential.<key>}`, `{connector.<key>}`, `{geo.<level>}`, `{session_id}`, `{index}` (`port` mode only), `{port}`, `{discovered_ip}`, `{auth.token}`, `{item.<key>}`. Filters: `|lower`, `|upper`, `|urlencode`, `|nospace` (drops everything but letters and digits: `los_angeles` becomes `losangeles`), `|or:fallback`. A composed template (`separator` + `parts`) drops parts whose `when` condition is false and any part that renders empty.

`{index}` is the slot's number and exists in `port` mode types only: a `session` type's proxies, the dynamic-sessions gateway included, are rendered again from their session id alone, so a session type cannot use `{index}` in any template, `udp` and `metadata` included. A `port_strategy: fixed` type keeps its slots' numbers only in the metadata `index: "{index}"`, so its templates use `{index}` only when its metadata has exactly that. A type's `metadata` keys cannot reuse names Octoprox sets on proxies itself, such as `provider`, `proxy_type`, `session_id`, `country`, `geo`, `discovered_ip` and `dynamic_sessions`. Saving a descriptor that breaks either rule, or testing it unsaved, fails with an error naming the template or key.

**The `geo` namespace** is the place the proxy being rendered is targeted at, and the only thing a template should read the country from. Octoprox sets it per render: for a pooled connector each slot group is rendered with one of the connector's listed countries (or the country a client asked for on demand), so `{geo.country}` is that group's country; for a dynamic-sessions request it is the country rendered for that request (the `-cc-` code or the allow-list pick), and `{geo.state}`, `{geo.state_name}` and `{geo.city}` are what the request asked for below it. `geo.state` is the ISO 3166-2 subdivision part (`NY`, `ENG`), `geo.state_name` that state's name as a slug (`new_york`, US states only, empty for any other subdivision), `geo.city` the city slug (`los_angeles`). Everything in `geo` is empty when nothing is targeted, so a part conditioned on it (`when: { field: geo.city }`) is dropped. The connector's country field itself is the list the admin configured and is never narrowed: a template that reads `{connector.<country field>}` gets the whole list, and the descriptor editor warns about it. Descriptors stored before the `geo` namespace existed were rewritten to it by a migration; nothing needs editing by hand.

Secret fields render as `{key}` runtime placeholders inside stored proxies; everything else is baked in.

### Proxy type modes

| Mode | What it does | Key settings |
|------|--------------|--------------|
| `session` | One gateway; each slot gets a fresh session id and the vendor rotates the exit IP. A connector can instead run the type with **dynamic sessions** (below). | `host`, `port`, `username`, `password`, `session_id` (`length`, `alphabet`, `prefix`), `session_mode_field`, `session_length_field` (`session_length_unit`), `targeting`, `udp` (`port`, `username_suffix`, see [HTTP/3 (UDP)](#http3-udp)) |
| `port` | One exit IP per slot. `port_strategy: sequential` uses `port + index` (Oxylabs); `fixed` keeps one port and pins the IP with `{discovered_ip}` in the username (Bright Data). IPs come from `known_ips` (vendor API) when configured, otherwise from `discovery` (a request made *through* the proxy). `discovery.country_path`, `state_path` and `city_path` record the place the endpoint reports (the state as an ISO 3166-2 code or a US state name, the city as a name), which routing uses until attribution resolves it; `discovery.vendor_operated` (default `true`) says the URL is the vendor's own service, so that place is the vendor's claim for IP attribution to judge at every level, while `false` marks a third-party echo whose place counts as independent evidence. Bright Data's echo reports state and city, Oxylabs' and Decodo's the city. The periodic refresh re-probes `refresh_concurrency` proxies at a time (default 8) and writes back only the ones that changed. | `port_strategy`, `discovery` (`url`, `ip_path`, `country_path`, `state_path`, `city_path`, `vendor_operated`, `refresh_concurrency`, retry limits), `known_ips` (`call`, `items`, `ip`, `country`, `state`, `city`) |
| `list` | The vendor API returns concrete `host:port` entries which Octoprox mirrors, including per-proxy credentials. `country`, `state` and `city` are the vendor's claims about each exit's place, judged by attribution like any other (Webshare lists a city per IP). | `list` (`call`, `items`, `host`, `port`, `username`, `password`, `protocol`, `country`, `state`, `city`, `identity`, `filter`) |

`host` and `port` are templates too, so a connector field can override the vendor default: `host: "{connector.gateway_host|or:proxy.geonode.io}"`, `port: "{connector.gateway_port|or:10000}"`. A port template must render to a number between 1 and 65535, and in `port` mode it is the first port of the sequence.

`count_field` (default `connector.num_proxies`) names the variable holding the desired slot count; in list mode it is an optional cap: the connector mirrors the first that many proxies the vendor lists (per listed country when the list call takes the country), and stops reading pages once it has them, so a small cap on a long list is a single request. `proxy_type_field` selects the proxy type from a select field when a descriptor has more than one.

**Dynamic sessions.** A `session` type provisions a fixed pool of sessions by default: `num_proxies` rows, each with a baked-in session id, and a group per country. Residential and mobile products do not need that. Set the connector field named by `session_mode_field` (default `connector.session_mode`) to `dynamic` and the connector holds exactly **one gateway row** whose credentials are rendered per request instead:

- a client `-sessid-<value>` is hashed, together with the project id, into a session id of the descriptor's `session_id` alphabet and length, so the same value reaches the vendor as the same session on every request and every gateway, with no shared state and without exposing the client's string;
- a request without `-sessid-` gets a freshly generated session id, so the vendor rotates the exit every request;
- `-cc-<code>` is rendered as `{geo.country}` for that request and into the vendor session id, so a client session holds one vendor session per country it asks for and returns to the same exit when it asks for that country again; the connector's country list, when set, is an allow-list (a request for an unlisted country skips the connector) and a request with no country gets one of the listed countries, the same one for the life of a client session and a random one per session-less request; host and port templates that reference `geo.country` are rendered per request too, so regional gateways work;
- `-st-<code>` and `-city-<slug>` are rendered as `{geo.state}` (or `{geo.state_name}`) and `{geo.city}`, and are part of the vendor session id too. Which levels a type can say is read off its templates: a part referencing `geo.state` or `geo.state_name` targets states, one referencing `geo.city` targets cities. A request naming a level the templates cannot carry skips the connector rather than being widened to the country; a type that only knows the state's name (`geo.state_name`) serves US states alone. `targeting` narrows the combinations the vendor accepts: `city_requires_state: true` (NetNut's `res_sc-us_texas_dallas`) and `state_or_city: true` (one of the two per request);
- `num_proxies` is ignored; the shipped descriptors hide it with `show_when` when dynamic;
- the field named by `exit_sample_field` (default `connector.exit_sample_percent`, 0-100, default 5) is the share of requests without a client session that preflight echoes to observe their exit, see [IP attribution]({{ site.baseurl }}/ip-attribution#preflight);
- the field named by `session_length_field` (no default) holds how long the vendor keeps a session's exit, in `session_length_unit` (`seconds`, `minutes` or `hours`, default `minutes`) or with its own `s`, `m` or `h` suffix (`10m`). Preflight trusts a client session's verdict no longer than that, since the vendor may give the same session id another exit afterwards. Left unset, or empty on the connector, the verdict keeps the full `preflight_session_ttl_seconds`.

The gateway row is not health-checked: no single exit speaks for a pool that hands out a new one per request, and a probe would only spend vendor traffic on judging a random exit. It is created healthy and the health checks skip it, so it is always routable; a dead credential or blocked gateway host shows up as failed client requests on the connector. Metrics, rate limits and quarantine attach to that one row, which is to say to the connector. Routing does not count rows either: the connector's share of a project's traffic comes from its [weight]({{ site.baseurl }}/routing-strategies#connector-weights), so one gateway row next to a fifty-slot pool takes half the requests at equal weights. IP attribution treats the row differently: its exits belong to sessions, not to the row, so nothing is written on it and its sightings come from preflight (see [IP attribution]({{ site.baseurl }}/ip-attribution#preflight)). The shipped Oxylabs, Bright Data, Decodo, IPRoyal and NetNut descriptors expose the choice as **Sessions: Fixed pool / Dynamic (unlimited)** on their session-based types; a custom descriptor adds a select field with values `pool` and `dynamic` under the key its `session_mode_field` names. Switching an existing pool connector to dynamic removes its slot rows on the next sync and creates the gateway row; sticky bindings to the removed rows rebind on the next request.

**Countries.** A connector field of type `country` (or a select with `options_preset: countries`) holds a *list* of ISO codes; the form offers a multi-select and the API accepts one code, a list or a comma-separated string. `num_proxies` (the `count_field`) is always per country. When the proxy type's `username`, `password`, `host` or `port` template references `{geo.country}`, slots are provisioned as one group per listed country, each rendered with `geo.country` set to that country and tagged with `geo` in its metadata. With the field left empty the type provisions one ungeo-targeted group and, for `session` mode, creates a group per country on demand when clients request it with `-cc-<code>`. A `list` type whose list call references `{geo.country}` (Webshare's `country_code__in`) works the same way: each listed country's list is read on its own, up to `num_proxies` per country, and with the field left empty the whole list is mirrored as one group, up to `num_proxies` in all. A list type creates no group on demand. When the templates do *not* reference `geo.country` but the type is `port` mode, the list becomes a discovery filter: ports are scanned (or known IPs picked) and only IPs whose reported country (`discovery.country_path`, `known_ips.country`) is listed are kept, `num_proxies` per country, stopping on the usual failure and duplicate limits or after `discovery.max_scan_ports` ports. In both cases the periodic refresh removes a proxy whose reported location leaves its allowed countries and the sync that follows replaces it. Templates render a list value as its single element, or comma-joined when it holds several.

### HTTP calls, auth flows, options and validation

- **Call**: `method`, `url`, `headers`, `params` (empty rendered values are dropped), `body` (JSON, strings templated), `auth` (name of an auth flow), `paginate: { next_url: <JMESPath> }`. A request the vendor answers with `429 Too Many Requests` is sent again up to 3 times: after the wait its `Retry-After` names, or after 5, 10 and 20 seconds when it names none. When `Retry-After` asks for more than 60 seconds, or a wait would take the call past 120 seconds of waiting in all, across its pages, the call fails with the `429` at once; a sync tries again on its next run. This holds for every call, the admin screens' options, validation and test calls included. A call that fails with a vendor error ends its error message, and its entry in the test panel's request list, with the first 200 characters of the vendor's reply, secrets redacted, so the reason shows (`returned HTTP 404: {"detail": "Invalid page."}`).
- **Auth flow** (`auth.<name>`): a call plus `token_path`; the token is cached for `ttl_seconds` and exposed as `{auth.token}`.
- **Options source** (`options.<name>`): a call plus `items`, `value`, `label`, `description`, `extra` (named JMESPath or value mappings), `enrich` (per-option follow-up calls with `when` and `merge`), `filter` and `cache_seconds`. `label` and `description` are evaluated over the enriched option, so they can mention values from follow-up calls. `group_by_value: true` collapses items sharing a value into one option with a `count` extra - how Bright Data turns a list of exit IPs into countries with IP counts.
- **Validation**: a call plus optional `success` predicate, `capture` (stored on the credential), `error_message` and `when`.

Value mappings turn API values into yours: `{ path: type, map: [{ starts_with: res, to: residential }], default: unknown }`.

## HTTP/3 (UDP)

A connector can carry HTTP/3 for [SOCKS5 clients that associate]({{ site.baseurl }}/connecting#http3-over-socks5-udp) when its provider's YAML declares where the vendor relays UDP, its HTTP/3 switch is on, and the gateways run their UDP relay, which is off by default (see [Reaching the relay]({{ site.baseurl }}/connecting#reaching-the-relay)).

**In the provider's YAML**, a `udp` block on a `session` proxy type says where the vendor relays UDP. Its `port` is a number, the same for every connector of the type (`port: 1080`), or a template, like the type's own `port`, so each connector can change it the way it changes the gateway port. Here a connector field holds it, with the vendor's port as its default:

```yaml
connector_fields:
  - key: gateway_host
    label: Gateway host
    default: res-v2.pr.plainproxies.com
  - key: gateway_port
    label: Gateway port
    type: number
    default: 8080
    min: 1
    max: 65535
  - key: udp_port
    label: HTTP/3 (UDP) port
    type: number
    default: 1080
    min: 1
    max: 65535
    help: The vendor's SOCKS5 port for HTTP/3, used while the connector's HTTP/3 switch is on.

proxy_types:
  - key: unlimited_residential
    mode: session
    host: "{connector.gateway_host|or:res-v2.pr.plainproxies.com}"
    port: "{connector.gateway_port|or:8080}"
    # username, password, ... as usual
    udp:
      port: "{connector.udp_port|or:1080}"
```

| Key | Meaning |
|-----|---------|
| `port` | The port the vendor relays UDP on with SOCKS5 UDP ASSOCIATE, on the same host as the type's proxies: a number from 1 to 65535, or a template that renders to one |
| `username_suffix` | Optional, added to the vendor session username for UDP only, for vendors that ask for a flag there; may be a template too. At most 255 bytes, and the whole username too |

Templates in the block render once per connector, from its settings and its credential, as the gateway port does; values that change per request (`{geo.*}`, `{session_id}`) are empty there. A connector whose port renders to no port from 1 to 65535, or whose suffix renders past 255 bytes, takes no UDP: its TCP goes on as before, and the gateways log why.

A `port` or `list` type with a `udp` block is refused when the YAML is saved. The provider builder edits the block as the proxy type's **HTTP/3 (UDP) port** (a number or a template, as the gateway **Port**) and **UDP username suffix**. The provider's details show `HTTP/3 :<port>` beside a type that declares one: the port, or a template's `|or:` default, or just `HTTP/3` for a template without one.

**On the connector**, the **HTTP/3 (UDP)** switch at the end of its General tab (the first tab of its provider's fields) turns HTTP/3 on, off by default (`udp_enabled` in the [API]({{ site.baseurl }}/api#http3-udp_enabled) and the [MCP tool]({{ site.baseurl }}/mcp)). The switch shows only when the connector's proxy type declares `udp`, and while it is on its line names the port the connector uses: the YAML's number, or the value of the connector field a `{connector.<key>|or:<n>}` template reads (`n` while that field is hidden, as a hidden field is not saved).

TCP keeps the connector's proxies either way: only an association goes to the SOCKS5 port, with the same rendered host, session username (plus the suffix) and password as the session's TCP requests, so a vendor that gives one session one exit on both ports gives the site one IP for both.

**Which connectors take it.** Only descriptor connectors whose proxy type runs sessions (`session` mode) and declares `udp`, with dynamic sessions or a fixed pool. Turning the switch on for any other connector is refused with the reason:

| Connector | Why not |
|-----------|---------|
| Cloud (AWS, GCP, Azure) | Its instances run Squid, which relays no UDP |
| Static list | Its entries are whatever proxies were listed, with no vendor relay behind them |
| `port` mode (sequential or fixed ports) | One exit per port, with no session to share with a SOCKS5 port |
| `list` mode (Webshare) | Per-entry endpoints from the vendor's list |
| `session` mode without `udp` | Its provider's YAML names no UDP relay |
| `session` mode whose `udp` port renders to no port | The value it renders to, such as `the UDP port renders to '70000', not a port from 1 to 65535` |

Only turning the switch on is checked: a connector whose switch is already on takes any other edit, one that gives the switch on again included (as the connector form does on every save), even after a YAML or settings change leaves it without UDP, and can always be turned off.

A connector with a [domain whitelist]({{ site.baseurl }}/domain-filtering) keeps its switch on but takes no UDP while the whitelist is set, since its connector is chosen before any datagram names a site. A blacklist applies to each QUIC connection by its site name. The proxy type and its `udp` block are read again, and the port rendered again, whenever the routing feed is built, so a credential edit that moves a connector to a type without one, a YAML edit that removes it, or a port that no longer renders to one stops its UDP too.

**Add `udp` only once every node runs 7.1.** A release before 7.1 does not know the key: a node on one logs a provider YAML that has it as invalid and leaves the provider out, so that node stops serving the provider's connectors. Upgrade every node first, then add the block to the YAML, by importing it again or in the provider builder.

**What vendors do.** Check the vendor before adding `udp` to its YAML: the block only tells Octoprox where to send UDP.

| Vendor | UDP |
|--------|-----|
| Plainproxies | SOCKS5 on port 1080 of the same host, with the same username: `udp: { port: 1080 }`, no suffix. A session keeps one exit on its HTTP port and on 1080. US exits often refuse UDP; a US session that starts with HTTP/3 gets one that carries it |
| Geonode | Unlimited Residential relays UDP on the account's SOCKS5 port (shown in its dashboard), with the same username and no flag. Its HTTP ports take no SOCKS5. A session has one exit per port, so a type keeps one exit for TCP and UDP only when its TCP goes to the SOCKS5 port too: `protocol: socks5`, with `udp.port` the same template as the type's `port`. Some exits relay no UDP. Its relay sends each answer to whichever gateway socket last sent to it, so keep one QUIC connection per SOCKS5 association: several at once in one association get each other's answers |
| Oxylabs | Refuses UDP |
| Bright Data, Decodo, IPRoyal, NetNut | Unknown |

To check a vendor yourself, fetch an IP echo through its HTTP port and through its SOCKS5 port with one session username, twice on each, and compare the exits. Use a session id the vendor accepts: some take digits only and rotate the exit on every request for any other id, which looks like a mismatch.

```bash
curl -s --proxy 'http://gate.vendor.example:8080' --proxy-user 'user-session-123456:pass' https://cloudflare.com/cdn-cgi/trace | grep '^ip='
curl -s --proxy 'socks5h://gate.vendor.example:1080' --proxy-user 'user-session-123456:pass' https://cloudflare.com/cdn-cgi/trace | grep '^ip='
```

That shows the exits match; whether the vendor relays UDP for a place shows on the first associations. There is no health check over UDP: a vendor that refuses an association, or whose relay never answers, shows on the Failures page under the connector, in its success rate and in [Needs attention]({{ site.baseurl }}/metrics#needs-attention), like a refused TCP tunnel. Turning the connector's HTTP/3 switch off, removing the `udp` block from its provider's YAML, or adding a domain whitelist ends the connector's live associations within about 5 seconds of the gateway receiving the change; their clients associate again and go to a connector that still takes UDP, or are refused.

## Configuration

| Setting | Env variable | Default |
|---------|--------------|---------|
| Descriptor directory | `OCTOPROX_PROVIDERS_DIR` | unset |
| Allow plain-http vendor APIs | `OCTOPROX_PROVIDER_EGRESS_ALLOW_HTTP` | `false` |
| Allow private/loopback vendor hosts | `OCTOPROX_PROVIDER_EGRESS_ALLOW_PRIVATE` | `false` |
| Request timeout (seconds) | `OCTOPROX_PROVIDER_HTTP_TIMEOUT_SECONDS` | `60` |
| Max response size (bytes, 0 = unlimited) | `OCTOPROX_PROVIDER_HTTP_MAX_RESPONSE_BYTES` | `52428800` |

The two egress overrides exist for development against local mocks; leave them off in production.

## API

See the [API reference]({{ site.baseurl }}/api).

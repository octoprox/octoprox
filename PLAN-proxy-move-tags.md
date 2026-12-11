# Plan: move a proxy between connectors, tags in the UI, stats by tag

Branch `worktree-proxy-move-connector`, from `main` at ce3a90b.

Split (Ivan, 2026-12-11): section 1 first, reviewed and released on its own; sections 2 and 3 (tags UI and stats by
tag) after that release. Section 1 built 2026-12-11, uncommitted.

Decisions taken (2026-12-11): static to static only; API and proxy panel; tag filter in API and UI; tag stats recorded
at request time; a List / By tag switch on the Proxies page; tags editable in the UI.

## 1. Move a proxy to another connector (PATCH keeps its ID)

- `ProxyUpdate.connector_id: str | None`. `ProxyService.update` checks the target with `_static_connector` (same
  project, static), and refuses with 400 when the proxy's current connector is not static. The same connector is a
  no-op.
- `ProxyRepository.update` also writes `connector_id`.
- `Proxy.audit_fields` gains `connector_id`, so History shows "Connector ID old -> new". New proxies' Created entries
  also list it.
- Nothing else is needed for routing: every proxy change recompiles the feed from Postgres, so the row leaves the old
  connector's section and hash ring and joins the new ones. Pins (`-prxy-<id>`) look the row up by ID.

Behaviour, as the user will see it:
- Kept: ID, pins, quarantine, health, exit reputation, the proxy's own counters and history.
- From the new connector from then on: rate limit, traffic cap, health interval, weight, reservations, enabled state.
- Left with the old connector: its traffic and failure charts and its exit IP list (recorded per request).
- Sticky sessions on the moved proxy in the old connector are placed again. No sync is asked for (both static).

UI: a Connector select in the proxy panel's form (the project's static connectors), shown only for a static proxy,
saved with the panel's other fields.

## 2. Tags: edit and filter

- API: `ProxyCreate` and `ProxyUpdate` trim each tag and drop empty and repeated ones (case kept). Needed because
  tags now key stats: "ops" and "ops " would be two tags.
- API: `GET /projects/{pid}/proxies?tag=a&tag=b` returns the proxies carrying every tag given (exact match).
- UI: a Tags field (the existing `ChipInput`) in the proxy panel and in the Add proxy form.
- UI: a Tags column on the Proxies table with a select filter of the project's tags, kept in the address like the
  Status and Connector filters.

## 3. Stats by tag, recorded at request time

Same path as host metrics (Hosts page), one more window kind:
- Redis: `TAG_METRICS_KEY = o6:tag:metrics:{project_id}:{connector_id}:{tag}` (tag last, so a colon in it is safe),
  a `TagWindows` kind, `MetricWindows.tags`, and a line in the Redis usage listing.
- Gateway metering: a request through a proxy counts on each of its tags as the routing snapshot has them (requests,
  successes, failures, latency, bytes). A proxy with two tags counts in both. Untagged proxies count in no tag.
  A tag edit counts from the next snapshot, within seconds.
- Postgres: `tag_metrics` table like `host_metrics` (project_id, connector_id, tag, granularity, timestamp, counts),
  index (project_id, granularity, timestamp), connector delete cascades. Migration `068_tag_metrics.py` in the
  self-contained raw SQL style. The HTTP/3 work also has an uncommitted 068: whichever lands second renumbers.
- Flush, compaction tiers and retention as host metrics (project's `metrics_retention_days`). Backups include it as
  they include host metrics.
- No cap on tags per window (Hosts has `host_metrics_max_hosts`). A project with thousands of tags in use writes that
  many rows a minute.
- History outlives deleted proxies (keyed by tag text). A tag added later counts only from then on.
- Mixed-version rollout: an older worker meets a tag window it doesn't know, logs "Unreadable metrics window left out
  of the flush" and drops it. Only while versions are mixed.

API (mirrors `/metrics/hosts`):
- `GET /projects/{pid}/metrics/tags?range=&connector_id=` - per tag: requests, success rate, failures, bytes, with a
  per-connector split, busiest first.
- `GET /projects/{pid}/metrics/tags/history?range=&connector_id=&top=&tags=` - busiest tags over time, the rest folded
  into one series.

UI: a List / By tag switch on the Proxies page (view in the address). By tag has the shared time range, KPIs, a
stacked chart and the table with the connector split, laid out like Hosts. Clicking a tag opens List filtered to it.
The chart, breakdown and KPI pieces move out of `HostsPage.tsx` into a shared component once, used by both pages.

## Docs and tests

- `docs/api.md`: `connector_id` on PATCH, the `tag` filter, the two tag metrics endpoints. `docs/metrics.md`: By tag.
- Tests: move allowed and refused (not static target, other project, not static source), History entry, pins and
  routing after a move; tag trimming; `?tag=` filter; metering counts per tag; window key round trip; flush, compaction,
  retention and backup of `tag_metrics`; the two endpoints.
- UI checks on desktop and phone size (panel form, Tags filter, By tag view).
- Not included: MCP (`octoprox_proxies` has no tag filter; there is no MCP proxy edit tool), failure kinds by tag,
  release notes (release.sh owns them).

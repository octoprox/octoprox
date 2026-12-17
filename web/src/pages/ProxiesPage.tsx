// Copyright 2026 Octoprox Authors
// SPDX-License-Identifier: Apache-2.0

import { useState, useRef, useMemo, useCallback, useEffect } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { ColumnDef, ColumnFiltersState, ColumnVisibilityState } from '@tanstack/react-table'
import { Plus, Trash2, Upload, Lock, ShieldOff, MapPin, AlertTriangle, HelpCircle } from 'lucide-react'
import {
  fetchProjectProxies, fetchProjectConnectors, createProjectProxy, updateProjectProxy, deleteProjectProxy,
  unquarantineProjectProxy, uploadProjectProxies, locateProjectProxy, Proxy, ProxyCreate, ProxyUpdate, ProxyUploadResponse, CredentialType,
} from '../api/client'
import { useProject } from '../contexts/ProjectContext'
import { useAuth } from '../contexts/AuthContext'
import { useToast } from '../contexts/ToastContext'
import { useDropGone, useUrlChoice, useUrlParams, useUrlTab } from '../hooks/useUrlState'
import { DataTable, createSelectionColumn, type DataTableFeatures } from '../components/DataTable'
import { Page } from '../components/layout/Page'
import { PROXY_STATUSES, ProxyStatusDot, ProxyStatusBadge, displayStatus, formatQuarantineRemaining } from '../components/ProxyStatus'
import { ConnectorLink } from '../components/RouteList'
import { ProviderLogo } from '../components/ProviderLogo'
import { useProviders } from '../hooks/useProviders'
import { EntityHistory } from '../components/audit/EntityHistory'
import { RichSelect, RichSelectOption } from '../components/RichSelect'
import { ProxyReputationSection } from '../components/geo/ExitIpReputation'
import { formatBytes, formatDate, formatDateTime } from '../utils/format'
import { Button, Input, Select, Label, Alert, ChipInput, Inspector, InspectorSection, StatGrid, KeyValue, ConfirmDialog, CopyButton, QueryContent, Segmented, Tabs } from '../components/ui'
import { ProxyTagsView } from './ProxyTagsView'

/** The panels that stay out of the address: forms to fill, not things to point a colleague at. */
type LocalPanel = 'new' | 'upload' | null

const PROTOCOLS = ['http', 'https', 'socks4', 'socks5']

/** What an open proxy shows: its details, or its History in their place. */
type ProxyView = 'details' | 'history'
const PROXY_VIEWS: readonly ProxyView[] = ['details', 'history']
const STATUS_CHOICES = ['', ...PROXY_STATUSES]
/** What the page shows: the proxies, or their traffic by tag. */
const PAGE_VIEWS = ['list', 'tag'] as const
const PAGE_VIEW_OPTIONS: { value: (typeof PAGE_VIEWS)[number]; label: string }[] = [
  { value: 'list', label: 'List' },
  { value: 'tag', label: 'By tag' },
]

/** One key for the Status, Connector and Tags filters, to tell the table's own changes from the address's. */
const filtersKey = (status: string, connector: string, tag: string) => `${status}|${connector}|${tag}`

/** ``tags`` with the comma- or line-separated tags typed in ``input`` added, each trimmed and kept once, as the API keeps them. */
const addTags = (tags: string[], input: string) => [...new Set([...tags, ...input.split(/[,\n]/).map((t) => t.trim()).filter(Boolean)])]
const sameTags = (a: string[], b: string[]) => a.length === b.length && a.every((tag, i) => tag === b[i])

export default function ProxiesPage() {
  const queryClient = useQueryClient()
  const { selectedProjectId } = useProject()
  const { canMutate } = useAuth()
  const toast = useToast()
  // The open proxy, its tab and the Status, Connector and Tags filters are in the address, so a link opens them.
  const [params, setUrl] = useUrlParams()
  const openId = params.get('open')
  const [view, setView, viewReveal] = useUrlTab(PROXY_VIEWS, 'details', 'view')
  const [statusFilter] = useUrlChoice('status', STATUS_CHOICES, '')
  const connectorFilter = params.get('connector') ?? ''
  const tagFilter = params.get('tag') ?? ''
  const [by, setBy] = useUrlChoice('by', PAGE_VIEWS, 'list')
  const [local, setLocal] = useState<LocalPanel>(null)
  const [pendingDelete, setPendingDelete] = useState<Proxy[] | null>(null)
  const openPanel = (id: string | null) => setUrl({ open: id, view: null })
  const openLocal = (panel: LocalPanel) => { setLocal(panel); openPanel(null) }
  // A proxy opened by a link replaces an add or upload panel left open.
  useEffect(() => { if (openId) setLocal(null) }, [openId])

  const proxiesQuery = useQuery({
    queryKey: ['proxies', selectedProjectId],
    queryFn: () => fetchProjectProxies(selectedProjectId!),
    enabled: !!selectedProjectId && by === 'list',
    refetchInterval: 10000, // statuses and counters move
  })
  const { data } = proxiesQuery
  const connectorsQuery = useQuery({
    queryKey: ['connectors', selectedProjectId],
    queryFn: () => fetchProjectConnectors(selectedProjectId!),
    enabled: !!selectedProjectId,
    refetchInterval: false,
  })
  const { data: connectorsData } = connectorsQuery
  const staticConnectors = useMemo(
    () => connectorsData?.connectors.filter((c) => c.credential_type === 'static_proxy_provider') || [],
    [connectorsData]
  )

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ['proxies', selectedProjectId] })
    queryClient.invalidateQueries({ queryKey: ['connectors', selectedProjectId] })
    queryClient.invalidateQueries({ queryKey: ['metrics', selectedProjectId] })
  }

  const unquarantineMutation = useMutation({
    mutationFn: (id: string) => unquarantineProjectProxy(selectedProjectId!, id),
    onSuccess: () => { invalidate(); toast.show('Released from quarantine; the gateways route to it again within a few seconds') },
    onError: (e: Error) => toast.show(e.message || 'Failed to release proxy', 'error'),
  })

  const deleteMutation = useMutation({
    mutationFn: async (proxies: Proxy[]) => {
      await Promise.all(proxies.map((p) => deleteProjectProxy(selectedProjectId!, p.id)))
      return proxies.length
    },
    onSuccess: (n, proxies) => {
      invalidate()
      if (openId && proxies.some((p) => p.id === openId)) openPanel(null)
      setPendingDelete(null)
      toast.show(n === 1 ? 'Proxy deleted' : `${n} proxies deleted`)
    },
    onError: (e: Error) => { setPendingDelete(null); toast.show(e.message || 'Delete failed', 'error') },
  })

  const proxies = useMemo(() => data?.proxies ?? [], [data])
  const openProxy = openId ? proxies.find((p) => p.id === openId) ?? null : null

  // Cloud proxies and session slots are replaced as they rotate, so a link to one goes stale. Judged on a list fetched
  // for this visit: a cached one can predate a proxy the link names.
  useDropGone(['open', 'view'], !!openId && !!data && !proxiesQuery.isFetching && !openProxy, 'That proxy no longer exists.')
  useDropGone(
    'connector',
    !!connectorFilter && !!connectorsData && !connectorsQuery.isFetching && !connectorsData.connectors.some((c) => c.id === connectorFilter),
    'That connector no longer exists.',
  )

  // The table owns its filters, starting from the address's, and reports each change back to it. When something
  // else changes them there (the sidebar entry, a link), the table starts again from the address.
  const initialFilters = useMemo<ColumnFiltersState>(() => [
    ...(statusFilter ? [{ id: 'status', value: statusFilter }] : []),
    ...(connectorFilter ? [{ id: 'connector', value: connectorFilter }] : []),
    ...(tagFilter ? [{ id: 'tags', value: tagFilter }] : []),
  ], [statusFilter, connectorFilter, tagFilter])
  const tableFilters = useRef(filtersKey(statusFilter, connectorFilter, tagFilter))
  const [tableKey, setTableKey] = useState(0)
  useEffect(() => {
    const linked = filtersKey(statusFilter, connectorFilter, tagFilter)
    if (linked === tableFilters.current) return
    tableFilters.current = linked
    setTableKey((k) => k + 1)
  }, [statusFilter, connectorFilter, tagFilter])
  const onFiltersChange = useCallback((filters: ColumnFiltersState) => {
    const value = (id: string) => String(filters.find((f) => f.id === id)?.value ?? '')
    tableFilters.current = filtersKey(value('status'), value('connector'), value('tags'))
    setUrl({ status: value('status'), connector: value('connector'), tag: value('tags') })
  }, [setUrl])

  // The statuses, connectors and tags in the rows, plus a link's when none of its rows is left, so the select names it.
  const statusOptions = useMemo(() => {
    const present = new Set(proxies.map(displayStatus))
    if (statusFilter) present.add(statusFilter)
    return [...present].sort().map((s) => ({ value: s, label: s }))
  }, [proxies, statusFilter])
  const connectorOptions = useMemo(() => {
    const names = new Map(proxies.map((p) => [p.connector_id, p.connector_name || p.connector_id]))
    if (connectorFilter && !names.has(connectorFilter)) {
      names.set(connectorFilter, connectorsData?.connectors.find((c) => c.id === connectorFilter)?.name ?? connectorFilter)
    }
    return [...names].map(([value, label]) => ({ value, label })).sort((a, b) => a.label.localeCompare(b.label))
  }, [proxies, connectorFilter, connectorsData])
  const tagOptions = useMemo(() => {
    const present = new Set(proxies.flatMap((p) => p.tags))
    if (tagFilter) present.add(tagFilter)
    return [...present].sort((a, b) => a.localeCompare(b)).map((t) => ({ value: t, label: t }))
  }, [proxies, tagFilter])

  const columns: ColumnDef<DataTableFeatures, Proxy>[] = useMemo(() => [
    ...(canMutate ? [createSelectionColumn<Proxy>()] : []),
    {
      accessorFn: (row: Proxy) => `${row.display_host}:${row.port}`,
      id: 'host',
      header: 'Host',
      meta: { filterVariant: 'text' as const },
      cell: ({ row }) => (
        <span className="font-mono text-xs inline-flex items-center gap-1.5 max-w-full">
          {row.original.username ? <Lock className="w-3 h-3 text-fg-subtle flex-none" /> : <span className="w-3 flex-none" />}
          <span className="truncate">{row.original.display_host}:{row.original.port}</span>
        </span>
      ),
    },
    {
      accessorKey: 'protocol',
      header: 'Proto',
      size: 80,
      // Exact: 'http' must not also show 'https'.
      filterFn: 'equalsString',
      meta: { filterVariant: 'select' as const },
      cell: ({ getValue }) => <span className="uppercase text-[11px] font-semibold text-fg-subtle">{getValue<string>()}</span>,
    },
    {
      // Filtered by id, which a link carries and a rename does not change; shown by name.
      id: 'connector',
      accessorFn: (row: Proxy) => row.connector_id,
      header: 'Connector',
      enableSorting: false,
      filterFn: 'equalsString',
      meta: { filterVariant: 'select' as const, filterOptions: connectorOptions },
      cell: ({ row }) => <span className="text-fg-muted truncate block">{row.original.connector_name || '-'}</span>,
    },
    {
      // A proxy shows under a tag when it carries it, whatever its other tags.
      id: 'tags',
      accessorFn: (row: Proxy) => row.tags.join(', '),
      header: 'Tags',
      size: 140,
      enableSorting: false,
      filterFn: (row, _columnId, value) => row.original.tags.includes(String(value)),
      meta: { filterVariant: 'select' as const, filterOptions: tagOptions },
      cell: ({ getValue }) => {
        const tags = getValue<string>()
        return tags ? <span className="text-xs text-fg-muted truncate block" title={tags}>{tags}</span> : <span className="text-fg-subtle">-</span>
      },
    },
    {
      id: 'country',
      accessorFn: (row: Proxy) => row.country ?? '',
      header: 'Country',
      size: 90,
      meta: { filterVariant: 'select' as const },
      cell: ({ row, getValue }) => {
        const code = getValue<string>()
        if (!code) return <span className="text-fg-subtle">-</span>
        return (
          <span className="inline-flex items-center gap-1 font-mono text-xs font-medium" title={row.original.location_conflict ? `Vendor claimed ${row.original.vendor_country ?? '?'}; attribution says ${code}` : row.original.location_verdict === 'open' ? `Vendor claimed ${row.original.vendor_country ?? '?'}; the independent sources disagree or none knows the IP, so the claim is open` : row.original.country_source ? `From ${row.original.country_source}` : undefined}>
            {code}
            {row.original.location_conflict && <AlertTriangle className="w-3 h-3 text-danger" />}
            {!row.original.location_conflict && row.original.location_verdict === 'open' && <HelpCircle className="w-3 h-3 text-warning" />}
          </span>
        )
      },
    },
    {
      id: 'status',
      accessorFn: (row: Proxy) => displayStatus(row),
      header: 'Status',
      size: 160,
      // Exact: 'healthy' must not also show 'unhealthy'.
      filterFn: 'equalsString',
      meta: { filterVariant: 'select' as const, filterOptions: statusOptions },
      cell: ({ row }) => <ProxyStatusDot proxy={row.original} />,
    },
    { accessorKey: 'request_count', header: 'Reqs', size: 80, meta: { align: 'right' as const }, cell: ({ getValue }) => getValue<number>().toLocaleString() },
    {
      accessorKey: 'success_rate',
      header: 'Success',
      size: 100,
      meta: { align: 'right' as const },
      cell: ({ getValue, row }) => (
        <span className={row.original.request_count > 0 && getValue<number>() < 90 ? 'text-danger' : ''}>
          {row.original.request_count > 0 ? `${getValue<number>().toFixed(1)}%` : '-'}
        </span>
      ),
    },
    {
      accessorKey: 'avg_latency_ms',
      header: 'Latency',
      size: 90,
      meta: { align: 'right' as const },
      cell: ({ getValue, row }) => (row.original.success_count > 0 ? `${Math.round(getValue<number>()).toLocaleString()} ms` : '-'),
    },
    {
      id: 'traffic',
      header: '↑ / ↓',
      size: 130,
      enableSorting: false,
      meta: { align: 'right' as const },
      cell: ({ row }) => (
        <span className="text-xs text-fg-muted whitespace-nowrap">
          {formatBytes(row.original.bytes_sent)} <span className="text-fg-subtle">/</span> {formatBytes(row.original.bytes_received)}
        </span>
      ),
    },
    ...(canMutate ? [{
      id: 'actions',
      header: '',
      size: 72,
      enableSorting: false,
      cell: ({ row }: { row: { original: Proxy } }) => (
        <div className="flex gap-0.5 justify-end">
          {row.original.quarantined && (
            <button
              onClick={() => unquarantineMutation.mutate(row.original.id)}
              className="p-1 rounded-sm text-warning hover:bg-warning-soft"
              title="Release from quarantine"
            >
              <ShieldOff className="w-4 h-4" />
            </button>
          )}
          <button
            onClick={() => setPendingDelete([row.original])}
            className="p-1 rounded-sm text-fg-subtle hover:text-danger hover:bg-danger-soft"
            title="Delete"
          >
            <Trash2 className="w-4 h-4" />
          </button>
        </div>
      ),
    }] as ColumnDef<DataTableFeatures, Proxy>[] : []),
  ], [canMutate, unquarantineMutation, statusOptions, connectorOptions, tagOptions])

  // A linked proxy shows once the list holds it, or the link is dropped; meanwhile no add or upload panel shows.
  const shownLocal = openId ? null : local
  const panelOpen = !!openProxy || !!shownLocal
  // With the panel open there is less room. Connector and traffic are shown in the
  // panel itself, so the table keeps host, status and the per-proxy numbers.
  const columnVisibility = useMemo<ColumnVisibilityState>(
    () => (panelOpen
      ? { protocol: false, connector: false, tags: false, traffic: false, actions: false }
      : { protocol: true, connector: true, tags: true, traffic: true, actions: true }),
    [panelOpen]
  )

  const bulkActions = useCallback((selected: Proxy[], clear: () => void) => (
    <>
      <button
        onClick={() => setPendingDelete(selected)}
        className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-danger hover:bg-danger-soft font-medium"
      >
        <Trash2 className="w-3.5 h-3.5" /> Delete selected
      </button>
      <button onClick={clear} className="text-primary hover:brightness-110">Clear</button>
    </>
  ), [])

  // Leaving By tag drops its range, metric and search; going there closes the open proxy.
  const switcher = (
    <Segmented
      options={PAGE_VIEW_OPTIONS}
      value={by}
      onChange={(next) => setBy(next, next === 'list' ? { range: null, metric: null, search: null } : { open: null, view: null })}
      label="Show"
    />
  )
  if (by === 'tag') return <ProxyTagsView switcher={switcher} />

  let panelNode: React.ReactNode = null
  if (openProxy) {
    panelNode = (
      <ProxyPanel
        key={openProxy.id}
        proxy={openProxy}
        connectorType={connectorsData?.connectors.find((c) => c.id === openProxy.connector_id)?.credential_type ?? null}
        staticConnectors={staticConnectors}
        canMutate={canMutate}
        view={view}
        onViewChange={setView}
        viewReveal={viewReveal}
        onClose={() => openPanel(null)}
        onRelease={() => unquarantineMutation.mutate(openProxy.id)}
        onDelete={() => setPendingDelete([openProxy])}
        onSaved={() => { invalidate(); toast.show('Proxy saved') }}
      />
    )
  } else if (shownLocal === 'new') {
    panelNode = (
      <NewProxyPanel
        connectors={staticConnectors}
        onClose={() => setLocal(null)}
        onCreated={() => { invalidate(); setLocal(null); toast.show('Proxy added - health check queued') }}
      />
    )
  } else if (shownLocal === 'upload') {
    panelNode = (
      <UploadPanel
        connectors={staticConnectors}
        onClose={() => setLocal(null)}
        onUploaded={() => invalidate()}
      />
    )
  }

  return (
    <Page
      title="Proxies"
      count={data?.total}
      actions={
        <>
          {switcher}
          {canMutate && (
            <>
              <Button
                variant="outline"
                size="sm"
                onClick={() => openLocal('upload')}
                disabled={staticConnectors.length === 0}
                title={staticConnectors.length === 0 ? 'Create a Static Proxy Provider connector first' : 'Upload proxies from CSV'}
              >
                <Upload className="w-3.5 h-3.5" /> Upload CSV
              </Button>
              <Button size="sm" onClick={() => openLocal('new')} disabled={staticConnectors.length === 0} title={staticConnectors.length === 0 ? 'Create a Static Proxy Provider connector first' : undefined}>
                <Plus className="w-3.5 h-3.5" /> Add proxy
              </Button>
            </>
          )}
        </>
      }
      panel={panelNode}
    >
      <QueryContent query={proxiesQuery} what="the proxies">
        <DataTable
          key={tableKey}
          columns={columns}
          data={proxies}
          defaultPageSize={20}
          emptyMessage={statusFilter || connectorFilter || tagFilter
            ? 'No proxies match these filters.'
            : 'No proxies yet. Connectors provision cloud and provider proxies automatically; static proxies can be added or uploaded here.'}
          enableRowSelection={canMutate}
          enableColumnFilters
          initialColumnFilters={initialFilters}
          onColumnFiltersChange={onFiltersChange}
          getRowId={(row) => row.id}
          onRowClick={(row) => openPanel(row.id)}
          activeRowId={openId}
          columnVisibility={columnVisibility}
          bulkActions={canMutate ? bulkActions : undefined}
        />
      </QueryContent>

      {pendingDelete && (
        <ConfirmDialog
          title={pendingDelete.length === 1 ? 'Delete proxy?' : `Delete ${pendingDelete.length} proxies?`}
          message={pendingDelete.length === 1
            ? <>Remove <span className="font-mono text-fg">{pendingDelete[0].display_host}:{pendingDelete[0].port}</span> from the pool. Traffic in flight will fail over to other proxies.</>
            : 'The selected proxies are removed from the pool. Traffic in flight fails over to the remaining proxies.'}
          onCancel={() => setPendingDelete(null)}
          onConfirm={() => deleteMutation.mutate(pendingDelete)}
          isLoading={deleteMutation.isPending}
        />
      )}
    </Page>
  )
}

// ---------------------------------------------------------------------------
// Panels

function ProxyPanel({ proxy, connectorType, staticConnectors, canMutate, view, onViewChange, viewReveal, onClose, onRelease, onDelete, onSaved }: {
  proxy: Proxy
  connectorType: CredentialType | null
  /** The project's static connectors: the ones a static proxy can be moved to. */
  staticConnectors: { id: string; name: string }[]
  canMutate: boolean
  view: ProxyView
  onViewChange: (view: ProxyView) => void
  viewReveal: object | null
  onClose: () => void
  onRelease: () => void
  onDelete: () => void
  onSaved: () => void
}) {
  const { selectedProjectId, selectedProject } = useProject()
  const toast = useToast()
  const { presets } = useProviders()
  // The state and city fields edit the hand-set pin only, each on its own; a place the databases resolved is shown as a placeholder.
  const pinnedState = proxy.state_source === 'manual' ? proxy.state_code || '' : ''
  const pinnedCity = proxy.city_source === 'manual' ? proxy.city || '' : ''
  const [form, setForm] = useState({ host: proxy.host, port: String(proxy.port), protocol: proxy.protocol, connector_id: proxy.connector_id, username: proxy.username || '', password: proxy.password || '', tags: proxy.tags, country: proxy.country || '', state: pinnedState, city: pinnedCity })
  const moving = form.connector_id !== proxy.connector_id
  const retagged = !sameTags(form.tags, proxy.tags)
  const dirty = retagged || form.host !== proxy.host || form.port !== String(proxy.port) || form.protocol !== proxy.protocol || moving || form.username !== (proxy.username || '') || form.password !== (proxy.password || '') || form.country !== (proxy.country || '') || form.state !== pinnedState || form.city !== pinnedCity

  const updateMutation = useMutation({
    mutationFn: (d: ProxyUpdate) => updateProjectProxy(selectedProjectId!, proxy.id, d),
    onSuccess: onSaved,
    onError: (e: Error) => toast.show(e.message || 'Failed to save proxy', 'error'),
  })
  const locateMutation = useMutation({
    mutationFn: () => locateProjectProxy(selectedProjectId!, proxy.id),
    onSuccess: (p) => { toast.show(p.country ? `Exit location: ${p.display_host} (${p.country})` : `Exit IP: ${p.display_host}`, 'success'); onSaved() },
    onError: (e: Error) => toast.show(e.message || 'Could not determine the exit location', 'error'),
  })
  const countryOptions: RichSelectOption[] = [
    { value: '', label: 'Unknown', description: 'Not selectable with -cc-' },
    ...(presets.countries ?? []).filter((o) => o.value).map((o) => ({ value: o.value, label: o.label, description: o.value })),
  ]

  // Only static-provider proxies are hand-edited; cloud and provider proxies are managed by their connector.
  const isStatic = connectorType === 'static_proxy_provider'
  // A static proxy moves to another static connector of the project under the same ID.
  const movable = canMutate && isStatic && staticConnectors.length > 1

  return (
    <Inspector
      title={<span className="font-mono text-[14px]">{proxy.display_host}:{proxy.port}</span>}
      subtitle={proxy.connector_name || 'No connector'}
      onClose={onClose}
      footer={canMutate && view === 'details' ? (
        <>
          <Button type="button" variant="danger-ghost" size="sm" onClick={onDelete}><Trash2 className="w-3.5 h-3.5" /> Delete</Button>
          <span className="flex-1" />
          <Button type="button" variant="outline" size="sm" onClick={onClose}>Close</Button>
          <Button type="submit" form="proxy-form" size="sm" disabled={!dirty || updateMutation.isPending}>{updateMutation.isPending ? 'Saving…' : 'Save changes'}</Button>
        </>
      ) : undefined}
    >
      <Tabs<ProxyView>
        tabs={[{ id: 'details', label: 'Details' }, { id: 'history', label: 'History' }]}
        active={view}
        onChange={onViewChange}
        reveal={viewReveal}
        className="pointer-coarse:*:min-h-11"
      />
      {/* Hidden rather than unmounted while History shows, so an edit not saved yet is still there afterwards. */}
      <div hidden={view === 'history'} className="space-y-4">
      <div className="flex items-center gap-2 flex-wrap">
        <ProxyStatusBadge proxy={proxy} />
        <span className="text-xs text-fg-muted">
          {proxy.quarantined
            ? `releases automatically in ${formatQuarantineRemaining(proxy.quarantine_remaining_seconds)}`
            : !proxy.connector_enabled
              ? 'connector is disabled'
              : proxy.status === 'degraded'
                ? 'success rate is below the healthy threshold'
                : proxy.tags.length > 0 ? proxy.tags.join(', ') : `added ${formatDate(proxy.created_at)}`}
        </span>
      </div>
      {proxy.quarantined && canMutate && (
        <Button type="button" variant="outline" size="sm" onClick={onRelease} className="text-warning border-warning-soft bg-warning-soft hover:bg-warning-soft">
          <ShieldOff className="w-3.5 h-3.5" /> Release now
        </Button>
      )}

      <InspectorSection title="Traffic">
        <StatGrid items={[
          { label: 'Requests', value: proxy.request_count.toLocaleString() },
          { label: 'Success', value: proxy.request_count > 0 ? `${proxy.success_rate.toFixed(1)}%` : '-', className: proxy.request_count > 0 && proxy.success_rate < 90 ? 'text-danger' : undefined },
          { label: 'Latency', value: proxy.success_count > 0 ? `${Math.round(proxy.avg_latency_ms)} ms` : '-' },
          { label: 'Sent ↑', value: formatBytes(proxy.bytes_sent) },
          { label: 'Received ↓', value: formatBytes(proxy.bytes_received) },
          { label: 'Failures', value: proxy.failure_count.toLocaleString(), className: proxy.failure_count > 0 ? 'text-danger' : undefined },
        ]} />
      </InspectorSection>

      <InspectorSection title="Configuration">
        <form id="proxy-form" onSubmit={(e) => { e.preventDefault(); updateMutation.mutate({ host: form.host, port: parseInt(form.port), protocol: form.protocol, username: form.username || undefined, password: form.password || undefined, ...(moving ? { connector_id: form.connector_id } : {}), ...(retagged ? { tags: form.tags } : {}), ...(isStatic && form.country !== (proxy.country || '') ? { country: form.country } : {}), ...(isStatic && form.state !== pinnedState ? { state: form.state } : {}), ...(isStatic && form.city !== pinnedCity ? { city: form.city } : {}) }) }} className="space-y-3">
          <div>
            <Label className="text-xs">Connector</Label>
            {movable ? (
              <>
                <Select value={form.connector_id} onChange={(e) => setForm({ ...form, connector_id: e.target.value })}>
                  {staticConnectors.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
                </Select>
                {moving && <p className="text-xs text-fg-subtle mt-1">Moves the proxy under the same ID, so -prxy- pins keep working. Its old connector keeps the traffic it already carried.</p>}
              </>
            ) : (
              <div className="min-h-9 px-3 rounded-lg bg-surface-raised text-fg-muted text-sm flex items-center gap-2">
                {connectorType && <ProviderLogo type={connectorType} className="w-4 h-4 text-[16px]" />}
                {proxy.connector_name && selectedProjectId ? (
                  <ConnectorLink projectId={selectedProjectId} connectorId={proxy.connector_id} className="flex-1 font-normal">{proxy.connector_name}</ConnectorLink>
                ) : (
                  <span className="truncate flex-1">{proxy.connector_name || '-'}</span>
                )}
                <Lock className="w-3.5 h-3.5 text-fg-subtle" />
              </div>
            )}
          </div>
          <div className="grid grid-cols-[minmax(0,1fr)_110px] gap-3">
            <div>
              <Label className="text-xs">Host</Label>
              <Input className="font-mono text-sm" value={form.host} onChange={(e) => setForm({ ...form, host: e.target.value })} disabled={!canMutate || !isStatic} required />
            </div>
            <div>
              <Label className="text-xs">Port</Label>
              <Input className="font-mono text-sm" type="number" value={form.port} onChange={(e) => setForm({ ...form, port: e.target.value })} disabled={!canMutate || !isStatic} required />
            </div>
          </div>
          <div>
            <Label className="text-xs">Protocol</Label>
            <Select value={form.protocol} onChange={(e) => setForm({ ...form, protocol: e.target.value })} disabled={!canMutate || !isStatic}>
              {PROTOCOLS.map((p) => <option key={p} value={p}>{p.toUpperCase()}</option>)}
            </Select>
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div>
              <Label className="text-xs">Username</Label>
              <Input value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} placeholder="Optional" disabled={!canMutate || !isStatic} autoComplete="off" />
            </div>
            <div>
              <Label className="text-xs">Password</Label>
              <Input type="password" value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} placeholder="Optional" disabled={!canMutate || !isStatic} autoComplete="new-password" />
            </div>
          </div>
          {canMutate && isStatic ? (
            <div>
              <ChipInput
                label="Tags"
                values={form.tags}
                onAdd={(input) => setForm((f) => ({ ...f, tags: addTags(f.tags, input) }))}
                onRemove={(index) => setForm((f) => ({ ...f, tags: f.tags.filter((_, i) => i !== index) }))}
                placeholder="Type a tag and press Enter…"
              />
              <p className="text-xs text-fg-subtle mt-1">Filter the list by tag, and see traffic and failures per tag.</p>
            </div>
          ) : proxy.tags.length > 0 && (
            <div>
              <Label className="text-xs">Tags</Label>
              <p className="text-sm text-fg-muted">{proxy.tags.join(', ')}</p>
            </div>
          )}
          {isStatic ? (
            <div>
              <Label className="text-xs">Exit country</Label>
              <div className="flex items-start gap-2">
                <div className="flex-1 min-w-0">
                  <RichSelect options={countryOptions} value={form.country} onChange={(v) => setForm({ ...form, country: v })} placeholder="Unknown" disabled={!canMutate} searchable />
                </div>
                {canMutate && (
                  <Button type="button" variant="outline" size="sm" onClick={() => locateMutation.mutate()} disabled={locateMutation.isPending} title="Request through this proxy to detect its exit IP and country">
                    <MapPin className="w-3.5 h-3.5" /> {locateMutation.isPending ? 'Detecting…' : 'Detect'}
                  </Button>
                )}
              </div>
              <p className="text-xs text-fg-subtle mt-1">Looked up through the proxy when it was added. Set it by hand if the lookup was wrong or unavailable.</p>
              <div className="grid grid-cols-2 gap-3 mt-3">
                <div>
                  <Label className="text-xs">Exit state</Label>
                  <Input value={form.state} onChange={(e) => setForm({ ...form, state: e.target.value })} placeholder={!pinnedState && proxy.state_code ? `${proxy.state_code} (databases)` : 'ISO 3166-2 code: NY, ON, ENG'} disabled={!canMutate} className="font-mono" />
                </div>
                <div>
                  <Label className="text-xs">Exit city</Label>
                  <Input value={form.city} onChange={(e) => setForm({ ...form, city: e.target.value })} placeholder={!pinnedCity && proxy.city ? `${proxy.city} (databases)` : 'e.g. New York'} disabled={!canMutate} />
                </div>
              </div>
              <p className="text-xs text-fg-subtle mt-1">What -st- and -city- requests match this proxy on. Leave empty to use the IP databases' answer; set them when you know where the IP really is.</p>
            </div>
          ) : (
            <p className="text-xs text-fg-subtle">Provisioned by its connector; edit the connector to change how these proxies are created.</p>
          )}
        </form>
      </InspectorSection>

      <InspectorSection title="Location">
        <KeyValue label="Country" value={proxy.country ? <span className="inline-flex items-center gap-1.5">{proxy.country}{proxy.country_source && <span className="text-fg-subtle font-sans text-xs">via {proxy.country_source}</span>}</span> : '-'} mono />
        {proxy.vendor_country && <KeyValue label="Vendor claimed" value={proxy.vendor_country} mono />}
        {proxy.state_code && <KeyValue label="State" value={<span className="inline-flex items-center gap-1.5">{proxy.state_code}{proxy.state_source && <span className="text-fg-subtle font-sans text-xs">via {proxy.state_source}</span>}</span>} mono />}
        {proxy.city && <KeyValue label="City" value={<span className="inline-flex items-center gap-1.5">{proxy.city}{proxy.city_source && <span className="text-fg-subtle font-sans text-xs">via {proxy.city_source}</span>}</span>} mono />}
        {proxy.location_conflict && (
          <div className="flex gap-2 p-2.5 rounded-lg bg-danger-soft text-danger text-xs leading-relaxed">
            <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
            <span>The vendor's declared location is contradicted by attribution. A project set to refuse the proxy on a contradiction skips it, and replaces it when it is a pooled session; one set to route on the evidence routes to it on the real place; one set to route on the vendor's claim routes to it on the claimed place and keeps the flag.</span>
          </div>
        )}
        {proxy.outside_declared_countries && (
          <div className="flex gap-2 p-2.5 rounded-lg bg-warning-soft text-warning text-xs leading-relaxed">
            <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
            <span>The exit is outside the connector's declared countries, so routing never uses this proxy. It is kept, not replaced: only a project set to refuse the proxy on a contradiction spends a fresh session. Widen the connector's countries, or wait for the vendor to move the exit.</span>
          </div>
        )}
        {!proxy.location_conflict && proxy.location_verdict === 'open' && (
          <div className="flex gap-2 p-2.5 rounded-lg bg-warning-soft text-warning text-xs leading-relaxed">
            <HelpCircle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
            <span>The vendor's declared location could not be judged: the independent sources disagree, or none of them knows this IP. A project set to refuse the proxy for an unknown exit skips it until a later sighting places it; one set to trust the vendor serves it on the vendor's word.</span>
          </div>
        )}
        {proxy.location?.city || proxy.location?.region ? <KeyValue label="Place" value={[proxy.location.city, proxy.location.region].filter(Boolean).join(', ')} /> : null}
        {proxy.location?.asn ? <KeyValue label="Network" value={`AS${proxy.location.asn}${proxy.location.organization ? ` ${proxy.location.organization}` : ''}`} /> : null}
        {(proxy.location?.is_hosting || proxy.location?.is_vpn || proxy.location?.is_public_proxy || proxy.location?.is_tor || proxy.location?.is_residential_proxy) && (
          <KeyValue label="Flags" value={[proxy.location.is_hosting && 'hosting', proxy.location.is_vpn && 'VPN', proxy.location.is_public_proxy && 'public proxy', proxy.location.is_tor && 'Tor', proxy.location.is_residential_proxy && 'residential proxy'].filter(Boolean).join(', ')} />
        )}
      </InspectorSection>

      {/* A row with an exit of its own (not a dynamic gateway) is avoided by its exit IP's records. */}
      {proxy.exit_ip && selectedProjectId && selectedProject?.exit_reputation !== 'off' && (
        <ProxyReputationSection projectId={selectedProjectId} ip={proxy.exit_ip} />
      )}

      <InspectorSection title="Details">
        <KeyValue
          label="ID"
          value={
            <span className="flex items-center justify-end gap-1 min-w-0">
              <span className="truncate" title={proxy.id}>{proxy.id}</span>
              <CopyButton text={proxy.id} label="Copy proxy ID, for -prxy- in the proxy username" />
            </span>
          }
          mono
        />
        <KeyValue label="Upstream host" value={proxy.host} mono />
        <KeyValue label="Successes" value={proxy.success_count.toLocaleString()} />
        <KeyValue label="Added" value={formatDateTime(proxy.created_at)} />
      </InspectorSection>
      </div>

      {view === 'history' && <EntityHistory entityType="proxy" entityId={proxy.id} />}
    </Inspector>
  )
}

function NewProxyPanel({ connectors, onClose, onCreated }: { connectors: { id: string; name: string }[]; onClose: () => void; onCreated: () => void }) {
  const { selectedProjectId } = useProject()
  const { presets } = useProviders()
  const [form, setForm] = useState({ host: '', port: '', protocol: 'http', connector_id: connectors[0]?.id ?? '', username: '', password: '', tags: [] as string[], country: '', state: '', city: '' })
  const [error, setError] = useState<string | null>(null)
  const countryOptions: RichSelectOption[] = [
    { value: '', label: 'Detect automatically', description: 'One request goes through the proxy after it is added' },
    ...(presets.countries ?? []).filter((o) => o.value).map((o) => ({ value: o.value, label: o.label, description: o.value })),
  ]
  const createMutation = useMutation({
    mutationFn: (d: ProxyCreate) => createProjectProxy(selectedProjectId!, d),
    onSuccess: onCreated,
    onError: (e: Error) => setError(e.message || 'Failed to create proxy'),
  })
  return (
    <Inspector
      title="Add proxy"
      subtitle="Manually managed proxy server"
      onClose={onClose}
      footer={
        <>
          <span className="flex-1" />
          <Button type="button" variant="outline" size="sm" onClick={onClose}>Cancel</Button>
          <Button type="submit" form="new-proxy-form" size="sm" disabled={!form.connector_id || createMutation.isPending}>{createMutation.isPending ? 'Adding…' : 'Add proxy'}</Button>
        </>
      }
    >
      <form
        id="new-proxy-form"
        className="space-y-3"
        onSubmit={(e) => {
          e.preventDefault()
          setError(null)
          createMutation.mutate({ host: form.host, port: parseInt(form.port), protocol: form.protocol, connector_id: form.connector_id, username: form.username || undefined, password: form.password || undefined, tags: form.tags.length > 0 ? form.tags : undefined, country: form.country || undefined, state: form.state || undefined, city: form.city || undefined })
        }}
      >
        {error && <Alert>{error}</Alert>}
        <div>
          <Label className="text-xs">Connector</Label>
          <Select value={form.connector_id} onChange={(e) => setForm({ ...form, connector_id: e.target.value })} required>
            {connectors.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
          </Select>
          <p className="text-xs text-fg-subtle mt-1">Only Static Proxy Provider connectors accept manually added proxies.</p>
        </div>
        <div className="grid grid-cols-[minmax(0,1fr)_110px] gap-3">
          <div>
            <Label className="text-xs">Host</Label>
            <Input className="font-mono text-sm" placeholder="203.0.113.10" value={form.host} onChange={(e) => setForm({ ...form, host: e.target.value })} required autoFocus />
          </div>
          <div>
            <Label className="text-xs">Port</Label>
            <Input className="font-mono text-sm" type="number" placeholder="8080" value={form.port} onChange={(e) => setForm({ ...form, port: e.target.value })} required />
          </div>
        </div>
        <div>
          <Label className="text-xs">Protocol</Label>
          <Select value={form.protocol} onChange={(e) => setForm({ ...form, protocol: e.target.value })}>
            {PROTOCOLS.map((p) => <option key={p} value={p}>{p.toUpperCase()}</option>)}
          </Select>
        </div>
        <div>
          <Label className="text-xs">Exit country</Label>
          <RichSelect options={countryOptions} value={form.country} onChange={(v) => setForm({ ...form, country: v })} placeholder="Detect automatically" searchable />
        </div>
        <div className="grid grid-cols-2 gap-3">
          <div>
            <Label className="text-xs">Exit state</Label>
            <Input value={form.state} onChange={(e) => setForm({ ...form, state: e.target.value })} placeholder="Optional, e.g. NY" className="font-mono" />
          </div>
          <div>
            <Label className="text-xs">Exit city</Label>
            <Input value={form.city} onChange={(e) => setForm({ ...form, city: e.target.value })} placeholder="Optional, e.g. New York" />
          </div>
        </div>
        <ChipInput
          label="Tags"
          values={form.tags}
          onAdd={(input) => setForm((f) => ({ ...f, tags: addTags(f.tags, input) }))}
          onRemove={(index) => setForm((f) => ({ ...f, tags: f.tags.filter((_, i) => i !== index) }))}
          placeholder="Optional, e.g. oxylabs"
        />
        <InspectorSection title="Authentication">
          <div className="grid grid-cols-2 gap-3">
            <div>
              <Label className="text-xs">Username</Label>
              <Input value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} placeholder="Optional" autoComplete="off" />
            </div>
            <div>
              <Label className="text-xs">Password</Label>
              <Input type="password" value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} placeholder="Optional" autoComplete="new-password" />
            </div>
          </div>
        </InspectorSection>
      </form>
    </Inspector>
  )
}

function UploadPanel({ connectors, onClose, onUploaded }: { connectors: { id: string; name: string }[]; onClose: () => void; onUploaded: () => void }) {
  const { selectedProjectId } = useProject()
  const [connectorId, setConnectorId] = useState(connectors[0]?.id ?? '')
  const [fileName, setFileName] = useState<string | null>(null)
  const [result, setResult] = useState<ProxyUploadResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)

  const uploadMutation = useMutation({
    mutationFn: ({ file, connectorId }: { file: File; connectorId: string }) => uploadProjectProxies(selectedProjectId!, file, connectorId),
    onSuccess: (r) => { setResult(r); setError(null); onUploaded() },
    onError: (e: Error) => { setError(e.message || 'Upload failed'); setResult(null) },
  })

  const submit = (e: React.SubmitEvent) => {
    e.preventDefault()
    const file = fileInputRef.current?.files?.[0]
    if (file && connectorId) uploadMutation.mutate({ file, connectorId })
  }

  return (
    <Inspector
      title="Upload proxies"
      subtitle="CSV or TXT, one proxy per line"
      onClose={onClose}
      footer={result ? (
        <>
          <span className="flex-1" />
          <Button size="sm" onClick={onClose}>Done</Button>
        </>
      ) : (
        <>
          <span className="flex-1" />
          <Button type="button" variant="outline" size="sm" onClick={onClose}>Cancel</Button>
          <Button type="submit" form="upload-form" size="sm" disabled={uploadMutation.isPending || !fileName}>{uploadMutation.isPending ? 'Uploading…' : 'Upload'}</Button>
        </>
      )}
    >
      {!result ? (
        <form id="upload-form" onSubmit={submit} className="space-y-4">
          {error && <Alert>{error}</Alert>}
          <div>
            <Label className="text-xs">Connector</Label>
            <Select value={connectorId} onChange={(e) => setConnectorId(e.target.value)} required>
              {connectors.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
            </Select>
          </div>
          <label className="block border border-dashed border-line-strong rounded-[10px] p-5 text-center cursor-pointer hover:border-primary hover:bg-primary-soft/40 transition-colors">
            <Upload className="w-5 h-5 mx-auto text-fg-subtle mb-1.5" />
            <span className="block text-sm">{fileName ? <span className="font-medium text-fg">{fileName}</span> : <><span className="font-medium text-fg">Choose a file</span> <span className="text-fg-muted">or drop it here</span></>}</span>
            <span className="block text-xs text-fg-muted mt-1">One proxy per line: <code className="bg-surface-raised px-1 rounded-sm font-mono">protocol://[user:pass@]host:port</code></span>
            <input ref={fileInputRef} type="file" accept=".csv,.txt" className="sr-only" onChange={(e) => setFileName(e.target.files?.[0]?.name ?? null)} required />
          </label>
        </form>
      ) : (
        <div className="space-y-4">
          <StatGrid items={[
            { label: 'Lines', value: result.total_lines },
            { label: 'Added', value: result.successful, className: 'text-success' },
            { label: 'Failed', value: result.failed, className: result.failed > 0 ? 'text-danger' : undefined },
          ]} />
          {result.errors.length > 0 && (
            <InspectorSection title="Errors">
              <div className="max-h-64 overflow-y-auto rounded-lg bg-danger-soft p-3 space-y-2">
                {result.errors.map((err, idx) => (
                  <div key={idx} className="text-xs text-danger">
                    <span className="font-medium">Line {err.line_number}:</span> {err.error}
                    <code className="block mt-0.5 text-[11px] font-mono opacity-80 break-all">{err.line}</code>
                  </div>
                ))}
              </div>
            </InspectorSection>
          )}
        </div>
      )}
    </Inspector>
  )
}

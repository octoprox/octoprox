// Copyright 2026 Octoprox Authors
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { ColumnDef } from '@tanstack/react-table'
import { Link2, Trash2, Plus, AlertTriangle } from 'lucide-react'
import {
  fetchGeoAccuracy, fetchGeoExits,
  fetchProjectConnectors, fetchProjectCredentials, fetchProjectCredential, fetchConnectorOptions,
  createProjectConnector, updateProjectConnector, deleteProjectConnector,
  Connector, CredentialType, ConnectorCreate, ConnectorUpdate, ConnectorOptions, ProviderField,
  RoutingConfig, RateLimitConfig, TrafficConfig, HealthCheckConfig, TrafficPeriod, TrafficLimitAction, TrafficLimitStatus, TRAFFIC_DEFAULTS, BYTES_PER_GB,
  Credential, CredentialDetail,
  connectorWeight, DEFAULT_ROUTING_WEIGHT, MAX_ROUTING_WEIGHT, fetchProjectTrafficSplit, ConnectorTrafficShare,
  HISTORY_RANGES,
} from '../api/client'
import { TrafficSplitPanel, formatShare } from '../components/TrafficSplit'
import { ACTION_LABEL, ConnectorTrafficSection, TrafficStatusBadge, TrafficUsageBar } from '../components/ConnectorTraffic'
import { ConnectorLatencySection } from '../components/ConnectorLatency'
import { useProject } from '../contexts/ProjectContext'
import { useTimeRange } from '../contexts/TimeRangeContext'
import { useAuth } from '../contexts/AuthContext'
import { useToast } from '../contexts/ToastContext'
import { useProviders } from '../hooks/useProviders'
import { useDropGone, useUrlParams, useUrlTab } from '../hooks/useUrlState'
import { invalidateAttention } from '../hooks/useProjectAttention'
import { DataTable, type DataTableFeatures } from '../components/DataTable'
import { Page, EmptyState } from '../components/layout/Page'
import { NewCredentialPanel, TypePicker, TypeCard } from '../components/CredentialForm'
import { GuardedLink } from '../components/RouteList'
import { EntityHistory } from '../components/audit/EntityHistory'
import { ProviderLogo } from '../components/ProviderLogo'
import { SchemaForm, MultiCountryPicker, defaultValues, evaluateCondition, isCountryField, serializeValues, splitCountries } from '../components/SchemaForm'
import { relativeTime, formatDateTime, formatDate, formatBytesDecimal, formatMoney, plural } from '../utils/format'
import { targetTotal, describeTarget, isDynamic, hasError, selectedProxyType, takesUdp, udpPortOfConnector } from '../utils/connectors'
import { coverageLabel } from '../components/geo/coverage'
import { MismatchSummary, rateClass, ratePercent } from '../components/geo/AccuracyDetails'
import { RichSelect, RichSelectOption } from '../components/RichSelect'
import { Button, Input, Label, Badge, Alert, ChipInput, Inspector, Tabs, Segmented, Select, ConfirmDialog, KeyValue, InspectorSection, InfoTip, CopyButton, QueryContent } from '../components/ui'

type DomainFilterMode = 'none' | 'whitelist' | 'blacklist'
type ConfigTab = string
/** What an open connector shows: its settings, or its History in their place. */
type EditorView = 'settings' | 'history'
const EDITOR_VIEWS: readonly EditorView[] = ['settings', 'history']

interface ConnectorFormData {
  name: string
  credential_id: string
  config: Record<string, string>
  routing_config: RoutingConfig
  rate_limit_config: RateLimitConfig
  traffic_config: TrafficConfig
  health_check_config: HealthCheckConfig
  udp_enabled: boolean
  enabled: boolean
}

const EMPTY_FORM: ConnectorFormData = { name: '', credential_id: '', config: {}, routing_config: {}, rate_limit_config: {}, traffic_config: {}, health_check_config: {}, udp_enabled: false, enabled: true }


// Health check intervals the form offers, in seconds; the API takes any from 10 to 86400.
const HEALTH_CHECK_CHOICES = [60, 300, 600, 1800, 3600]

/** "1 min", "10 min", "1 hour", or seconds when it is not whole minutes. */
const everyLabel = (seconds: number) => {
  if (seconds % 3600 === 0) return `${seconds / 3600} ${plural(seconds / 3600, 'hour', 'hours')}`
  if (seconds % 60 === 0) return `${seconds / 60} min`
  return `${seconds} s`
}

const WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
const DEFAULT_LIMIT_GB = 100
const ACTION_HELP: Record<TrafficLimitAction, string> = {
  alert: 'Keeps routing. The connector is flagged in the lists, the Overview and the logs, and the Prometheus gauge moves.',
  block: 'Stops handing the connector new requests; the other connectors share its weight. Transfers already running finish.',
  interrupt: 'Stops new requests and closes the transfers still running on the connector, on every gateway.',
}

// ---------------------------------------------------------------------------
// Helpers shared by the table and the editor

const CLOUD_TYPES = new Set(['aws', 'gcp', 'azure'])

const getDefaultConfig = (type: CredentialType | null, options?: ConnectorOptions, fields?: ProviderField[]): Record<string, string> => {
  switch (type) {
    case 'static_proxy_provider':
      return {}
    case 'aws':
      return { instance_name: '', region: options?.aws_regions[0]?.code || 'us-east-1', instance_type: options?.aws_instance_types[0]?.code || 't3.micro', key_pair_name: '', security_group: '', tags: '{}', min_proxies: '1', max_proxies: '10', min_rotation_period_minutes: '60', max_rotation_period_minutes: '1440' }
    case 'gcp':
      return { project_id: '', instance_name: '', zone: options?.gcp_zones[0]?.code || 'us-central1-a', machine_type: options?.gcp_machine_types[0]?.code || 'e2-micro', network: 'default', tags: '{}', min_proxies: '1', max_proxies: '10', min_rotation_period_minutes: '60', max_rotation_period_minutes: '1440' }
    case 'azure':
      return { subscription_id: '', resource_group: '', instance_name: '', location: options?.azure_locations[0]?.code || 'eastus', vm_size: options?.azure_vm_sizes[0]?.code || 'Standard_B1s', vnet_name: '', subnet_name: '', ssh_public_key: '', tags: '{}', min_proxies: '1', max_proxies: '10', min_rotation_period_minutes: '60', max_rotation_period_minutes: '1440' }
    default:
      return fields ? defaultValues(fields) : {}
  }
}

const groupLabel = (group: string) => (group === 'general' ? 'General' : group.charAt(0).toUpperCase() + group.slice(1).replace(/_/g, ' '))

// ---------------------------------------------------------------------------
// Page

export default function ConnectorsPage() {
  const queryClient = useQueryClient()
  const { selectedProjectId } = useProject()
  const { canMutate } = useAuth()
  const { labelFor, isLoading: providersLoading } = useProviders()
  const toast = useToast()
  // The open connector is in `open=`, its History in `view=` and its config tab in `config=`. Add connector stays
  // here: a link never opens a create form.
  const [params, setUrl] = useUrlParams()
  const openId = params.get('open')
  const [creating, setCreating] = useState(false)
  const [pendingDelete, setPendingDelete] = useState<Connector | null>(null)

  const connectorsQuery = useQuery({
    queryKey: ['connectors', selectedProjectId],
    queryFn: () => fetchProjectConnectors(selectedProjectId!),
    enabled: !!selectedProjectId,
    refetchInterval: 15000, // proxy counts and provisioning errors
  })
  const { data: connectorsData } = connectorsQuery

  // An opened connector, by a click here or a link, closes Add connector, so the two never both hold the panel.
  useEffect(() => { if (openId) setCreating(false) }, [openId])
  // The sub-tabs belong to the connector they were picked on.
  const openPanel = (id: string) => { if (id !== openId) setUrl({ open: id, view: null, config: null }) }
  const closePanel = () => setUrl({ open: null, view: null, config: null })
  const startCreating = () => { closePanel(); setCreating(true) }
  // A link to a connector deleted since, or in another project, is dropped once a fresh list says so: a list
  // cached from an earlier visit may predate the connector.
  useDropGone(
    ['open', 'view', 'config'],
    !!openId && !!connectorsData && !connectorsQuery.isFetching && !connectorsData.connectors.some((c) => c.id === openId),
    'That connector no longer exists.',
  )

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteProjectConnector(selectedProjectId!, id),
    onSuccess: (_r, id) => {
      queryClient.invalidateQueries({ queryKey: ['connectors', selectedProjectId] })
      queryClient.invalidateQueries({ queryKey: ['traffic-split', selectedProjectId] })
      queryClient.invalidateQueries({ queryKey: ['proxies', selectedProjectId] })
      queryClient.invalidateQueries({ queryKey: ['project', selectedProjectId] })
      invalidateAttention(queryClient, selectedProjectId)
      if (id === openId) closePanel()
      setPendingDelete(null)
      toast.show('Connector deleted')
    },
    onError: (e: Error) => { setPendingDelete(null); toast.show(e.message || 'Failed to delete connector', 'error') },
  })

  const connectors = connectorsData?.connectors ?? []
  // Same query the Traffic split panel uses (shared cache), so the Weight column shows the panel's numbers.
  const [splitRange] = useTimeRange(HISTORY_RANGES)
  const { data: trafficSplit } = useQuery({
    queryKey: ['traffic-split', selectedProjectId, splitRange],
    queryFn: () => fetchProjectTrafficSplit(selectedProjectId!, splitRange),
    enabled: !!selectedProjectId && connectors.length > 1,
    refetchInterval: 15000,
  })
  const shares = useMemo(() => {
    if (!trafficSplit) return null
    return new Map<string, ConnectorTrafficShare>(trafficSplit.connectors.map((c) => [c.connector_id, c]))
  }, [trafficSplit])
  const openConnector = openId ? connectors.find((c) => c.id === openId) ?? null : null

  const columns: ColumnDef<DataTableFeatures, Connector>[] = useMemo(() => [
    {
      accessorKey: 'name',
      header: 'Connector',
      meta: { filterVariant: 'text' as const },
      cell: ({ row }) => (
        <span className="inline-flex items-center gap-2.5 max-w-full">
          <ProviderLogo type={row.original.credential_type} className="w-5 h-5 text-[20px]" />
          <span className="font-medium truncate">{row.original.name}</span>
        </span>
      ),
    },
    {
      id: 'credential',
      accessorFn: (row: Connector) => row.credential_name || 'Unknown',
      header: 'Credential',
      meta: { filterVariant: 'text' as const },
      // The name keeps its room and the type is cut first, as one truncated line did. On a touch screen the link is as
      // tall as the row lets it be, without making the row taller.
      cell: ({ row }) => (
        <span className="flex items-center gap-1 min-w-0 text-fg-muted">
          {row.original.credential_name && selectedProjectId ? (
            <GuardedLink
              to={`/projects/${selectedProjectId}/credentials?open=${row.original.credential_id}`}
              className="inline-flex items-center flex-none max-w-full hover:text-primary hover:underline pointer-coarse:min-h-11 pointer-coarse:-my-3"
            >
              <span className="truncate">{row.original.credential_name}</span>
            </GuardedLink>
          ) : (
            <span className="flex-none max-w-full truncate">{row.original.credential_name || 'Unknown'}</span>
          )}
          <span className="text-fg-subtle truncate">· {labelFor(row.original.credential_type)}</span>
        </span>
      ),
    },
    {
      accessorKey: 'proxy_count',
      header: 'Proxies',
      // Not 150: that is TanStack's default size, which DataTable reads as unsized and floors at 170.
      size: 160,
      cell: ({ row }) => {
        const max = targetTotal(row.original)
        const n = row.original.proxy_count
        if (isDynamic(row.original)) {
          return (
            <span className="inline-flex items-center gap-2.5" title={describeTarget(row.original)}>
              <span className="tabular-nums font-medium">{n}</span>
              <span className="text-fg-subtle text-xs">dynamic</span>
            </span>
          )
        }
        return (
          <span className="inline-flex items-center gap-2.5" title={describeTarget(row.original)}>
            <span className="tabular-nums font-medium">{n}{max != null && <span className="text-fg-subtle font-normal"> / {max}</span>}</span>
            {max != null && max > 0 && (
              <span className="w-16 h-1 rounded-full bg-primary-soft overflow-hidden inline-block">
                <span className="block h-full bg-primary rounded-full" style={{ width: `${Math.min(100, (n / max) * 100)}%` }} />
              </span>
            )}
          </span>
        )
      },
    },
    {
      id: 'weight',
      accessorFn: (row: Connector) => connectorWeight(row.routing_config),
      header: 'Weight',
      size: 120,
      cell: ({ row }) => {
        const weight = connectorWeight(row.original.routing_config)
        const share = shares?.get(row.original.id)
        const title = share == null
          ? undefined
          : share.excluded_reason === 'disabled'
            ? 'Disabled: takes no traffic'
            : share.excluded_reason === 'reserved_only'
              ? 'Serves only requests naming a country it reserves: takes no untargeted requests'
            : share.excluded_reason === 'no_eligible_proxies'
              ? 'No healthy proxy right now: takes no traffic'
              : `About ${formatShare(share.expected_share)} of untargeted requests at the current weights and health`
        return (
          <span className="inline-flex items-center gap-2" title={title}>
            <span className="tabular-nums font-medium">{weight}</span>
            {share != null && <span className="text-fg-subtle text-xs tabular-nums">{share.excluded_reason ? '-' : formatShare(share.expected_share)}</span>}
          </span>
        )
      },
    },
    {
      id: 'traffic',
      accessorFn: (row: Connector) => row.traffic_usage?.total_bytes ?? 0,
      header: 'Traffic',
      size: 190,
      cell: ({ row }) => (row.original.traffic_usage ? <TrafficUsageBar usage={row.original.traffic_usage} compact /> : <span className="text-fg-subtle">-</span>),
    },
    {
      id: 'status',
      accessorFn: (row: Connector) => (hasError(row) ? 'Error' : row.traffic_usage?.pending ? 'Pending' : row.traffic_usage?.blocked ? 'Over limit' : row.enabled ? 'Enabled' : 'Disabled'),
      header: 'Status',
      size: 170,
      meta: { filterVariant: 'select' as const },
      cell: ({ row }) => (
        <span className="inline-flex items-center gap-1.5 flex-wrap">
          {hasError(row.original) && (
            <Badge color="red" className="inline-flex items-center gap-1" title={row.original.last_error ?? undefined}>
              <AlertTriangle className="w-3 h-3" /> Error
            </Badge>
          )}
          {row.original.traffic_usage && <TrafficStatusBadge usage={row.original.traffic_usage} />}
          <Badge color={row.original.enabled ? 'green' : 'gray'}>{row.original.enabled ? 'Enabled' : 'Disabled'}</Badge>
        </span>
      ),
    },
    {
      accessorKey: 'updated_at',
      header: 'Updated',
      size: 100,
      cell: ({ getValue }) => <span className="text-fg-muted text-xs" title={formatDateTime(getValue<string>())}>{relativeTime(getValue<string>())}</span>,
    },
    ...(canMutate ? [{
      id: 'actions',
      header: '',
      size: 56,
      enableSorting: false,
      cell: ({ row }: { row: { original: Connector } }) => (
        <div className="flex justify-end">
          <button onClick={() => setPendingDelete(row.original)} className="p-1 rounded-sm text-fg-subtle hover:text-danger hover:bg-danger-soft" title="Delete">
            <Trash2 className="w-4 h-4" />
          </button>
        </div>
      ),
    }] as ColumnDef<DataTableFeatures, Connector>[] : []),
  ], [canMutate, labelFor, shares, selectedProjectId])

  let panelNode: React.ReactNode = null
  // The editor waits for the providers: a descriptor connector's config tabs come from them, and `config=` is
  // checked against those tabs.
  if (openConnector && !providersLoading) {
    panelNode = (
      <ConnectorEditor
        key={openConnector.id}
        connector={openConnector}
        siblings={connectors}
        canMutate={canMutate}
        onClose={closePanel}
        onDelete={() => setPendingDelete(openConnector)}
        onSaved={() => toast.show('Connector saved')}
      />
    )
  } else if (creating && !openId) {
    panelNode = (
      <ConnectorEditor
        key="new"
        siblings={connectors}
        canMutate={canMutate}
        onClose={() => setCreating(false)}
        onSaved={(c) => { setCreating(false); toast.show(`Connector "${c.name}" created`) }}
      />
    )
  }

  const errored = connectors.filter(hasError)

  return (
    <Page
      title="Connectors"
      count={connectorsData?.total}
      subtitle={connectors.length > 0 ? `${connectors.reduce((a, c) => a + c.proxy_count, 0)} proxies provisioned` : 'Where this project\'s proxies come from'}
      actions={canMutate ? <Button size="sm" onClick={startCreating}><Plus className="w-3.5 h-3.5" /> Add connector</Button> : undefined}
      panel={panelNode}
    >
      <QueryContent query={connectorsQuery} what="the connectors">
        {connectors.length === 0 ? (
          <EmptyState
            icon={<Link2 />}
            title="No connectors yet"
            description="A connector turns a credential into proxies: cloud instances, provider sessions or a static list you manage yourself."
            action={canMutate ? <Button size="sm" onClick={startCreating}><Plus className="w-3.5 h-3.5" /> Add connector</Button> : undefined}
          />
        ) : (
          <>
            {connectors.length > 1 && selectedProjectId && (
              <TrafficSplitPanel projectId={selectedProjectId} onOpenConnector={openPanel} className="mb-4" />
            )}
            <DataTable
              columns={columns}
              data={connectors}
              getRowId={(row) => row.id}
              onRowClick={(row) => openPanel(row.id)}
              activeRowId={openConnector?.id ?? null}
              columnVisibility={panelNode ? { updated_at: false, actions: false, traffic: false } : {}}
            />
            {errored.map((c) => (
              <Alert key={c.id} className="flex items-start gap-2.5 text-[12.5px]">
                <AlertTriangle className="w-4 h-4 flex-none mt-0.5" />
                <span>
                  <b className="font-semibold">{c.name}</b> failed {c.consecutive_errors} {plural(c.consecutive_errors, 'time', 'times')} in a row:{' '}
                  <span className="font-mono text-xs">{c.last_error}</span>{' '}
                  <button onClick={() => openPanel(c.id)} className="underline font-medium">Open connector</button>
                </span>
              </Alert>
            ))}
          </>
        )}
      </QueryContent>
      {pendingDelete && (
        <ConfirmDialog
          title="Delete connector?"
          message={<>Remove <b className="text-fg">{pendingDelete.name}</b> and its {pendingDelete.proxy_count} prox{pendingDelete.proxy_count === 1 ? 'y' : 'ies'} from the pool. Cloud instances it manages are terminated.</>}
          onCancel={() => setPendingDelete(null)}
          onConfirm={() => deleteMutation.mutate(pendingDelete.id)}
          isLoading={deleteMutation.isPending}
        />
      )}
    </Page>
  )
}

// ---------------------------------------------------------------------------
// Editor: create (type → configure) or edit, with nested credential creation.
// Stays mounted across the nested step so the form is not lost.

function ConnectorEditor({ connector, siblings, canMutate, onClose, onDelete, onSaved }: {
  connector?: Connector
  /** The project's connectors, used to preview this one's share of traffic. */
  siblings: Connector[]
  canMutate: boolean
  onClose: () => void
  onDelete?: () => void
  onSaved: (c: Connector) => void
}) {
  const queryClient = useQueryClient()
  const { selectedProjectId } = useProject()
  const { get: getProvider, presets, labelFor } = useProviders()
  const isEdit = !!connector
  const readOnly = !canMutate

  const [type, setType] = useState<CredentialType | null>((connector?.credential_type as CredentialType) ?? null)
  const provider = getProvider(type)
  const isCloud = !!type && CLOUD_TYPES.has(type)
  const isDescriptor = provider?.kind === 'descriptor'
  const descriptorFields = provider?.connector_fields ?? []
  const tabsFor = (t: CredentialType): { id: ConfigTab; label: string }[] => {
    const common = [{ id: 'routing', label: 'Routing' }, { id: 'rate_limiting', label: 'Rate limiting' }, { id: 'traffic', label: 'Traffic' }]
    if (t === 'static_proxy_provider') return [{ id: 'general', label: 'General' }, ...common]
    if (isDescriptor) {
      const groups: string[] = []
      for (const f of descriptorFields) if (!groups.includes(f.group)) groups.push(f.group)
      if (groups.length === 0) groups.push('general')
      return [...groups.map((g) => ({ id: g, label: groupLabel(g) })), ...common]
    }
    return [{ id: 'infrastructure', label: 'Infrastructure' }, { id: 'scaling', label: 'Scaling' }, { id: 'advanced', label: 'Advanced' }, ...common]
  }
  const [formData, setFormData] = useState<ConnectorFormData>(() => {
    if (!connector) return EMPTY_FORM
    const configForForm: Record<string, string> = {}
    for (const [key, value] of Object.entries(connector.config || {})) {
      configForForm[key] = key === 'tags' && typeof value === 'object' ? JSON.stringify(value) : Array.isArray(value) ? value.join(',') : String(value ?? '')
    }
    return {
      name: connector.name,
      credential_id: connector.credential_id,
      config: configForForm,
      routing_config: connector.routing_config || {},
      rate_limit_config: connector.rate_limit_config || {},
      traffic_config: connector.traffic_config || {},
      health_check_config: connector.health_check_config || {},
      udp_enabled: connector.udp_enabled ?? false,
      enabled: connector.enabled,
    }
  })
  const [weightText, setWeightText] = useState<string>(() => String(connectorWeight(connector?.routing_config)))
  // An open connector's config tab and Settings/History view are in the address; a new connector's stay here.
  const configTabs = type ? tabsFor(type).map((t) => t.id) : []
  const [linkedTab, setLinkedTab, tabReveal] = useUrlTab<ConfigTab>(configTabs, configTabs[0] ?? 'general', 'config')
  const [newTab, setNewTab] = useState<ConfigTab>('general')
  const activeTab = isEdit ? linkedTab : newTab
  const setActiveTab = (tab: ConfigTab) => (isEdit ? setLinkedTab(tab) : setNewTab(tab))
  const [linkedView, setView, viewReveal] = useUrlTab<EditorView>(EDITOR_VIEWS, 'settings', 'view')
  const view: EditorView = isEdit ? linkedView : 'settings'
  const [error, setError] = useState<string | null>(null)
  const [creatingCredential, setCreatingCredential] = useState(false)
  // Declared here with the other state: every hook must run on every render, including the
  // type-picker render before `type` is chosen, or React sees more hooks once a type is picked.
  const [limitText, setLimitText] = useState<string>(() => (connector?.traffic_config?.limit_bytes ? String(connector.traffic_config.limit_bytes / BYTES_PER_GB) : ''))
  const [priceText, setPriceText] = useState<string>(() => (connector?.traffic_config?.price_per_gb != null ? String(connector.traffic_config.price_per_gb) : ''))

  const { data: credentialsData } = useQuery({
    queryKey: ['credentials', selectedProjectId],
    queryFn: () => fetchProjectCredentials(selectedProjectId!),
    enabled: !!selectedProjectId,
    refetchInterval: false,
  })
  const { data: optionsData } = useQuery({
    queryKey: ['connector-options'],
    queryFn: fetchConnectorOptions,
    refetchInterval: false,
    staleTime: Infinity,
  })
  // Descriptor connectors need the credential's config for show_when conditions
  // (e.g. session fields only for residential) and for remote option lookups.
  const { data: selectedCredentialData } = useQuery({
    queryKey: ['credential', selectedProjectId, formData.credential_id],
    queryFn: () => fetchProjectCredential(selectedProjectId!, formData.credential_id),
    enabled: !!selectedProjectId && !!formData.credential_id && isDescriptor,
    refetchInterval: false,
  })

  const credentialsForType: Credential[] = useMemo(
    () => credentialsData?.credentials.filter((c) => c.type === type) || [],
    [credentialsData, type]
  )

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ['connectors', selectedProjectId] })
    queryClient.invalidateQueries({ queryKey: ['traffic-split', selectedProjectId] })
    queryClient.invalidateQueries({ queryKey: ['project', selectedProjectId] })
    invalidateAttention(queryClient, selectedProjectId)
  }
  const createMutation = useMutation({
    mutationFn: (data: ConnectorCreate) => createProjectConnector(selectedProjectId!, data),
    onSuccess: (c) => { invalidate(); onSaved(c) },
    onError: (e: Error) => setError(e.message || 'Failed to create connector'),
  })
  const updateMutation = useMutation({
    mutationFn: (data: ConnectorUpdate) => updateProjectConnector(selectedProjectId!, connector!.id, data),
    onSuccess: (c) => { invalidate(); onSaved(c) },
    onError: (e: Error) => setError(e.message || 'Failed to update connector'),
  })

  const handleTypeSelect = (t: CredentialType) => {
    setType(t)
    const creds = credentialsData?.credentials.filter((c) => c.type === t) || []
    const p = getProvider(t)
    setFormData({ ...EMPTY_FORM, credential_id: creds.length === 1 ? creds[0].id : '', config: getDefaultConfig(t, optionsData, p?.connector_fields) })
    setActiveTab(t === 'static_proxy_provider' ? 'general' : p?.kind === 'descriptor' ? (p.connector_fields[0]?.group ?? 'general') : 'infrastructure')
  }

  const handleConfigChange = (key: string, value: string, fill?: Record<string, string>) => {
    setFormData((prev) => ({ ...prev, config: { ...prev.config, [key]: value, ...(fill ?? {}) } }))
  }

  const schemaScopes = { credential: (selectedCredentialData?.config as Record<string, unknown>) ?? {}, connector: formData.config }
  // The proxy type the connector uses, and whether it can turn HTTP/3 (UDP) on, as the API decides it: its provider's
  // YAML declares a UDP relay for it. Null until its credential loads.
  const proxyType = selectedProxyType(provider, selectedCredentialData?.config as Record<string, unknown> | undefined, formData.config)
  const udpKind = takesUdp(proxyType)
  // A type that cannot take it saves it off; one not known yet leaves the stored switch alone.
  const udpForSubmit = (): boolean | undefined => (udpKind === true ? formData.udp_enabled : udpKind === false ? false : undefined)
  // The countries the connector lists, from whichever field its type keeps them in; none means every country.
  const countryKey = isDescriptor ? descriptorFields.find(isCountryField)?.key : 'countries'
  const listedCountries = countryKey ? splitCountries(formData.config[countryKey]) : []
  // What is stored: reservations narrowed to the list, and no exclusions beside one.
  const routingForSubmit = (): RoutingConfig => {
    const { reserved_countries: reserved = [], excluded_countries: excluded = [], ...rest } = formData.routing_config
    const kept = listedCountries.length ? reserved.filter((c) => listedCountries.includes(c)) : reserved
    return { ...rest, ...(kept.length ? { reserved_countries: kept } : {}), ...(!listedCountries.length && excluded.length ? { excluded_countries: excluded } : {}) }
  }

  const prepareConfigForSubmit = (config: Record<string, string>): Record<string, unknown> => {
    const result: Record<string, unknown> = { ...config }
    if (config.tags) {
      try { result.tags = JSON.parse(config.tags) } catch { result.tags = {} }
    }
    const countries = splitCountries(config.countries)
    if (countries.length) result.countries = countries
    else delete result.countries
    return result
  }

  const handleSubmit = (e: React.SubmitEvent) => {
    e.preventDefault()
    setError(null)
    if (!formData.credential_id) { setError('Select or create a credential first.'); return }
    const preparedConfig = isDescriptor ? serializeValues(descriptorFields, formData.config, schemaScopes) : prepareConfigForSubmit(formData.config)
    if (isEdit) {
      updateMutation.mutate({ name: formData.name, credential_id: formData.credential_id, enabled: formData.enabled, config: preparedConfig, routing_config: routingForSubmit(), rate_limit_config: formData.rate_limit_config, traffic_config: formData.traffic_config, health_check_config: formData.health_check_config, udp_enabled: udpForSubmit() })
    } else {
      createMutation.mutate({ name: formData.name, credential_id: formData.credential_id, config: preparedConfig, routing_config: routingForSubmit(), rate_limit_config: formData.rate_limit_config, traffic_config: formData.traffic_config, health_check_config: formData.health_check_config, udp_enabled: udpForSubmit(), enabled: formData.enabled })
    }
  }

  // --- Nested step: create a credential of this type, then come back with it selected.
  if (creatingCredential && type) {
    return (
      <NewCredentialPanel
        fixedType={type}
        crumb={isEdit ? 'Edit connector' : 'New connector'}
        onBack={() => setCreatingCredential(false)}
        onClose={onClose}
        onCreated={(cred: CredentialDetail) => {
          setFormData((prev) => ({ ...prev, credential_id: cred.id }))
          setCreatingCredential(false)
        }}
      />
    )
  }

  // --- Step 1 (create only): choose the type
  if (!type) {
    return (
      <Inspector title="Add connector" subtitle="Step 1 of 2 · Type" onClose={onClose}>
        <TypePicker onPick={handleTypeSelect} hint="Choose where the proxies come from." />
      </Inspector>
    )
  }

  // --- Routing tab
  const getRoutingMode = (): DomainFilterMode => {
    const rc = formData.routing_config
    if ('domain_whitelist' in rc) return 'whitelist'
    if ('domain_blacklist' in rc) return 'blacklist'
    return 'none'
  }
  const getRoutingDomainsArray = (): string[] => {
    const rc = formData.routing_config
    if (rc.domain_whitelist && rc.domain_whitelist.length > 0) return rc.domain_whitelist
    if (rc.domain_blacklist && rc.domain_blacklist.length > 0) return rc.domain_blacklist
    return []
  }
  const withoutDomains = (): RoutingConfig => {
    const { domain_whitelist: _allowed, domain_blacklist: _blocked, ...rest } = formData.routing_config
    return rest
  }
  const handleRoutingModeChange = (mode: DomainFilterMode) => {
    if (mode === 'none') { setFormData({ ...formData, routing_config: withoutDomains() }); return }
    const domains = getRoutingDomainsArray()
    setFormData({ ...formData, routing_config: { ...withoutDomains(), ...(mode === 'whitelist' ? { domain_whitelist: domains } : { domain_blacklist: domains }) } })
  }
  const setRoutingDomains = (domains: string[]) => {
    const mode = getRoutingMode()
    setFormData({ ...formData, routing_config: { ...withoutDomains(), ...(mode === 'whitelist' ? { domain_whitelist: domains } : { domain_blacklist: domains }) } })
  }
  // Reserved and excluded countries. A connector listing countries reserves only listed ones and excludes none.
  const reservedCountries = formData.routing_config.reserved_countries ?? []
  const excludedCountries = formData.routing_config.excluded_countries ?? []
  const setRoutingCountries = (key: 'reserved_countries' | 'excluded_countries', codes: string[]) => {
    const { [key]: _drop, ...rest } = formData.routing_config
    setFormData({ ...formData, routing_config: codes.length ? { ...rest, [key]: codes } : rest })
  }
  const allReserved = listedCountries.length > 0 && listedCountries.every((c) => reservedCountries.includes(c))
  const countryOptions = presets.countries ?? []
  const reservableOptions = listedCountries.length
    ? countryOptions.filter((o) => listedCountries.includes(o.value.toUpperCase()))
    : countryOptions.filter((o) => !excludedCountries.includes(o.value.toUpperCase()))
  const weight = connectorWeight(formData.routing_config)
  // The field holds what is typed (so clearing it does not snap back to 1 mid-edit); the config gets the normalised number.
  const setWeight = (raw: string) => {
    setWeightText(raw)
    const { weight: _drop, ...rest } = formData.routing_config
    const n = Math.floor(Number(raw))
    if (raw.trim() === '' || !Number.isFinite(n) || n === DEFAULT_ROUTING_WEIGHT) { setFormData({ ...formData, routing_config: rest }); return }
    setFormData({ ...formData, routing_config: { ...rest, weight: Math.min(Math.max(n, 1), MAX_ROUTING_WEIGHT) } })
  }
  const settleWeight = () => setWeightText(String(weight))
  // Preview: this connector at the edited weight against the siblings' saved weights.
  const otherWeight = siblings.filter((c) => c.id !== connector?.id && c.enabled).reduce((a, c) => a + connectorWeight(c.routing_config), 0)
  const previewShare = formData.enabled ? (weight / (weight + otherWeight)) * 100 : null
  const addRoutingDomain = (input: string) => {
    const newDomains = input.split(/[\n,]+/).map((d) => d.trim().toLowerCase()).filter((d) => d)
    if (newDomains.length === 0) return
    const existing = getRoutingDomainsArray()
    const unique = newDomains.filter((d) => !existing.includes(d))
    if (unique.length > 0) setRoutingDomains([...existing, ...unique])
  }
  const removeRoutingDomain = (index: number) => setRoutingDomains(getRoutingDomainsArray().filter((_, i) => i !== index))

  const renderRoutingTab = () => (
    <div className="space-y-4">
      <div>
        <Label className="text-xs">
          <span className="inline-flex items-center gap-1.5">
            <span>Weight</span>
            <InfoTip label="About weight">
              Relative share of the project's traffic against its other connectors, 1 to {MAX_ROUTING_WEIGHT}. Weights 1 and 3 split requests 25/75. The share does not depend on how many proxies the connector holds, so a dynamic connector with one gateway row and a pool of fifty slots split evenly at equal weights. Connectors that cannot serve a request (disabled, no healthy proxy, filtered domain or country) are skipped and the rest share by the same ratios.
            </InfoTip>
          </span>
        </Label>
        <div className="flex items-center gap-3 mt-1">
          <Input type="number" min={1} max={MAX_ROUTING_WEIGHT} step={1} value={weightText} onChange={(e) => setWeight(e.target.value)} onBlur={settleWeight} disabled={readOnly} className="w-24 px-3 py-1.5 text-sm" />
          <span className="text-xs text-fg-muted">
            {previewShare != null && allReserved && 'Every country it lists is reserved, so it takes no requests that name no country; the weight splits its reserved countries with the other connectors reserving them.'}
            {previewShare == null && 'Disabled connectors take no traffic.'}
            {previewShare != null && !allReserved && otherWeight === 0 && (siblings.filter((c) => c.id !== connector?.id).length === 0 ? 'The only connector in this project; weight matters once a second one is added.' : 'The only enabled connector; it takes every request until another one is enabled.')}
            {previewShare != null && !allReserved && otherWeight > 0 && <>About <b className="font-semibold text-fg">{formatShare(previewShare)}</b> of untargeted requests at the other connectors' current weights ({weight} of {weight + otherWeight}).</>}
          </span>
        </div>
      </div>
      <div>
        <Label className="text-xs">
          <span className="inline-flex items-center gap-1.5">
            <span>Reserved countries</span>
            <InfoTip label="About reserved countries">
              Requests naming a reserved country go only to the connectors reserving it, split by their weights. When none of them can serve it (disabled, over its traffic limit, every proxy resting), the request fails instead of going to another connector. Requests naming no country keep off this connector's exits in its reserved countries. A domain filter narrows the reservation: hosts this connector refuses go to the others.
            </InfoTip>
          </span>
        </Label>
        <div className="mt-1">
          <MultiCountryPicker options={reservableOptions} value={reservedCountries.join(',')} onChange={(val) => setRoutingCountries('reserved_countries', splitCountries(val))} disabled={readOnly} placeholder={reservedCountries.length ? 'Reserve another country' : 'None reserved'} />
        </div>
        <p className="text-xs text-fg-muted mt-1.5">
          {listedCountries.length ? 'Pick from the countries this connector lists.' : 'Any country this connector serves.'}
          {selectedProjectId && <> Every connector at once: <Link to={`/projects/${selectedProjectId}/countries`} className="text-primary hover:underline">Countries</Link>.</>}
        </p>
      </div>
      {listedCountries.length === 0 && (
        <div>
          <Label className="text-xs">Excluded countries</Label>
          <div className="mt-1">
            <MultiCountryPicker options={countryOptions.filter((o) => !reservedCountries.includes(o.value.toUpperCase()))} value={excludedCountries.join(',')} onChange={(val) => setRoutingCountries('excluded_countries', splitCountries(val))} disabled={readOnly} placeholder={excludedCountries.length ? 'Exclude another country' : 'None excluded'} />
          </div>
          <p className="text-xs text-fg-muted mt-1.5">Every country except these. Requests for them go to the other connectors, and exits found in them take no traffic.</p>
        </div>
      )}
      <div>
        <Label className="text-xs">Domain filter mode</Label>
        <div className="flex gap-1.5 mt-1 flex-wrap">
          {([{ value: 'none', label: 'No restriction' }, { value: 'whitelist', label: 'Whitelist' }, { value: 'blacklist', label: 'Blacklist' }] as const).map((option) => (
            <button
              key={option.value}
              type="button"
              onClick={() => handleRoutingModeChange(option.value)}
              className={`px-2.5 py-1 text-[12.5px] font-medium rounded-full border transition-colors ${getRoutingMode() === option.value ? 'border-primary bg-primary-soft text-primary-soft-fg' : 'border-line text-fg-muted hover:border-line-strong hover:text-fg'}`}
            >
              {option.label}
            </button>
          ))}
        </div>
        <p className="text-xs text-fg-muted mt-1.5">
          {getRoutingMode() === 'none' && 'All domains can be routed through this connector\'s proxies.'}
          {getRoutingMode() === 'whitelist' && 'Only the listed domains can be routed through this connector\'s proxies.'}
          {getRoutingMode() === 'blacklist' && 'All domains except the listed ones can be routed through this connector\'s proxies.'}
        </p>
      </div>
      {getRoutingMode() !== 'none' && (
        <div>
          <ChipInput
            label={getRoutingMode() === 'whitelist' ? 'Allowed domains' : 'Blocked domains'}
            values={getRoutingDomainsArray()}
            onAdd={addRoutingDomain}
            onRemove={removeRoutingDomain}
            placeholder="Type a domain and press Enter…"
          />
          <p className="text-xs text-fg-muted mt-1">Subdomains are included automatically (<code className="bg-surface-raised px-1 rounded-sm">bing.com</code> also matches <code className="bg-surface-raised px-1 rounded-sm">www.bing.com</code>).</p>
        </div>
      )}
      {!(connector && isDynamic(connector)) && renderHealthChecks()}
    </div>
  )

  // The install's interval, which every connector reports; a new connector in an empty project has none to ask.
  const installHealthInterval = (connector ?? siblings[0])?.default_health_check_interval
  const renderHealthChecks = () => {
    const own = formData.health_check_config.interval_seconds
    const choices = own && !HEALTH_CHECK_CHOICES.includes(own) ? [...HEALTH_CHECK_CHOICES, own].sort((a, b) => a - b) : HEALTH_CHECK_CHOICES
    return (
      <div className="border-t border-line pt-3">
        <Label className="text-xs">Health checks</Label>
        <Select
          value={own ?? ''}
          onChange={(e) => setFormData({ ...formData, health_check_config: e.target.value ? { interval_seconds: Number(e.target.value) } : {} })}
          className="px-3 py-2.5 sm:py-1.5 text-base sm:text-sm mt-1"
          disabled={readOnly}
          aria-label="Health check interval"
        >
          <option value="">{installHealthInterval ? `Install default, every ${everyLabel(installHealthInterval)}` : 'Install default'}</option>
          {choices.map((seconds) => <option key={seconds} value={seconds}>Every {everyLabel(seconds)}</option>)}
        </Select>
        <p className="text-xs text-fg-muted mt-1.5">How often each of this connector's proxies is checked. Each check is a request through the proxy, so a large list of fixed exits can be checked less often than a residential pool.</p>
      </div>
    )
  }

  // HTTP/3 (UDP): one switch; the relay it goes through is the one the provider's YAML declares for the proxy type,
  // its port a number or a template this connector's settings fill.
  const udpRelay = proxyType?.udp ?? null
  const udpPort = udpRelay
    ? udpPortOfConnector(udpRelay.port, formData.config, descriptorFields, (f) => evaluateCondition(f.show_when, schemaScopes))
    : null
  const udpPortLine = udpPort == null
    ? "the vendor's SOCKS5 port the provider's YAML names"
    : `the vendor's SOCKS5 port ${udpPort}, as ${typeof udpRelay?.port === 'number' ? "the provider's YAML says" : "this connector's settings give it"}`
  // The gateway sends no UDP through a connector with a domain whitelist, as it picks the connector before any site.
  const udpWhitelisted = (formData.routing_config.domain_whitelist?.length ?? 0) > 0
  const renderUdp = () => (
    <div className="border-t border-line pt-3">
      <div className="flex items-center justify-between gap-4">
        <Label className="text-xs mb-0">
          <span className="inline-flex items-center gap-1.5">
            <span>HTTP/3 (UDP)</span>
            <InfoTip label="About HTTP/3 (UDP)">
              Lets SOCKS5 clients send HTTP/3 (QUIC) through this connector with UDP ASSOCIATE. UDP goes through only once the deployment turns on the gateways' UDP relay, which is off by default. The provider's YAML names the vendor's UDP port: the gateway opens a SOCKS5 UDP relay there, on the host of the connector's proxies, with the same vendor session as the client's TCP requests, so both leave from one exit IP. Only connectors with this switch on take UDP. A domain whitelist turns UDP off; a blacklist applies to each QUIC connection by the site it asks for, and one whose site is unknown is let through.
            </InfoTip>
          </span>
        </Label>
        {!readOnly && <Toggle checked={formData.udp_enabled} onChange={(on) => setFormData({ ...formData, udp_enabled: on })} />}
      </div>
      {formData.udp_enabled && udpWhitelisted && <p className="text-xs text-warning mt-1.5">This connector has a domain whitelist, so it takes no UDP until the whitelist is removed.</p>}
      <p className="text-xs text-fg-muted mt-1.5">
        {formData.udp_enabled
          ? `On: UDP goes to ${udpPortLine}; TCP keeps this connector's proxies.`
          : 'Off: this connector takes no UDP. Clients\' HTTP/3 goes to connectors with it on, or stays on TCP.'}
      </p>
    </div>
  )

  // On a touch screen the switch takes a 44 px tap without the row growing; the knob sits on the track, not the label.
  const Toggle = ({ checked, onChange }: { checked: boolean; onChange: (v: boolean) => void }) => (
    <label className="relative inline-flex items-center justify-end cursor-pointer shrink-0 pointer-coarse:min-w-11 pointer-coarse:min-h-11 pointer-coarse:-my-3">
      <input type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} className="sr-only peer" />
      <div className="relative w-9 h-5 bg-surface-raised peer-focus:outline-hidden peer-focus:ring-2 peer-focus:ring-ring rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:inset-s-[2px] after:bg-white after:border-line-strong after:border after:rounded-full after:h-4 after:w-4 after:transition-all peer-checked:bg-primary" />
    </label>
  )

  const renderRateLimitingTab = () => (
    <div className="space-y-3">
      <div className="flex items-center justify-between">
        <Label className="text-xs mb-0">Enable rate limiting</Label>
        <Toggle
          checked={!!formData.rate_limit_config.max_requests}
          onChange={(on) => setFormData({ ...formData, rate_limit_config: on ? { max_requests: 100, window_seconds: 60, quarantine_seconds_min: 60, quarantine_seconds_max: 300 } : {} })}
        />
      </div>
      {formData.rate_limit_config.max_requests ? (
        <>
          <div className="grid grid-cols-2 gap-3">
            {([
              ['max_requests', 'Max requests'], ['window_seconds', 'Window (seconds)'],
              ['quarantine_seconds_min', 'Min quarantine (s)'], ['quarantine_seconds_max', 'Max quarantine (s)'],
            ] as const).map(([key, label]) => (
              <div key={key}>
                <Label className="text-xs">{label}</Label>
                <Input
                  type="number"
                  min={1}
                  className="px-3 py-1.5 text-sm"
                  value={formData.rate_limit_config[key] || ''}
                  onChange={(e) => setFormData({ ...formData, rate_limit_config: { ...formData.rate_limit_config, [key]: parseInt(e.target.value) || 1 } })}
                />
              </div>
            ))}
          </div>
          <div className="flex items-center justify-between gap-4 border-t border-line pt-3">
            <Label className="text-xs mb-0">Sticky session quarantine <span className="font-normal text-fg-subtle">- block fallback to other proxies for sticky sessions</span></Label>
            <Toggle
              checked={!!formData.rate_limit_config.sticky_quarantine}
              onChange={(v) => setFormData({ ...formData, rate_limit_config: { ...formData.rate_limit_config, sticky_quarantine: v } })}
            />
          </div>
        </>
      ) : (
        <p className="text-xs text-fg-muted">No rate limiting applied. Proxies handle requests without throttling.</p>
      )}
    </div>
  )

  // --- Traffic tab: period, limit, action at the limit, price per GB
  const tc = formData.traffic_config
  const period: TrafficPeriod = tc.period ?? TRAFFIC_DEFAULTS.period
  const resetDay = tc.reset_day ?? TRAFFIC_DEFAULTS.reset_day
  const action: TrafficLimitAction = tc.action ?? TRAFFIC_DEFAULTS.action
  const warnPercent = tc.warn_percent ?? TRAFFIC_DEFAULTS.warn_percent
  const limitStatus: TrafficLimitStatus = tc.limit_status ?? TRAFFIC_DEFAULTS.limit_status
  const currency = tc.currency ?? TRAFFIC_DEFAULTS.currency
  const setTraffic = (patch: Partial<TrafficConfig>) => {
    const next: TrafficConfig = { ...formData.traffic_config, ...patch }
    // Drop keys back at their default (or cleared) so the stored config only holds explicit choices.
    for (const key of Object.keys(next) as (keyof TrafficConfig)[]) {
      const v = next[key]
      if (v === undefined || v === null || (key in TRAFFIC_DEFAULTS && v === TRAFFIC_DEFAULTS[key as keyof typeof TRAFFIC_DEFAULTS])) delete next[key]
    }
    setFormData({ ...formData, traffic_config: next })
  }
  const setPeriod = (p: TrafficPeriod) => setTraffic({ period: p, reset_day: p === 'week' && resetDay > 7 ? 1 : resetDay })
  const setLimitGb = (raw: string) => {
    setLimitText(raw)
    const n = Number(raw)
    if (raw.trim() === '' || !Number.isFinite(n) || n <= 0) { setTraffic({ limit_bytes: undefined }); return }
    setTraffic({ limit_bytes: Math.round(n * BYTES_PER_GB) })
  }
  const setPrice = (raw: string) => {
    setPriceText(raw)
    const n = Number(raw)
    if (raw.trim() === '' || !Number.isFinite(n) || n < 0) { setTraffic({ price_per_gb: undefined }); return }
    setTraffic({ price_per_gb: n })
  }
  const usage = connector?.traffic_usage ?? null
  const limitEnabled = tc.limit_bytes != null

  const renderTrafficTab = () => (
    <div className="space-y-4">
      {/* Stacked on a phone, where the period's three choices and the reset day do not fit side by side. */}
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <div>
          <Label className="text-xs">
            <span className="inline-flex items-center gap-1.5">
              <span>Period</span>
              <InfoTip label="About the period">
                Usage and spend count from the start of the period and reset at its end. Match your vendor's billing cycle: a monthly plan renewing on the 15th is a monthly period with reset day 15. Periods are in UTC.
              </InfoTip>
            </span>
          </Label>
          <Segmented options={[{ value: 'day', label: 'Daily' }, { value: 'week', label: 'Weekly' }, { value: 'month', label: 'Monthly' }] as { value: TrafficPeriod; label: string }[]} value={period} onChange={setPeriod} size="sm" className="mt-1" />
        </div>
        {period !== 'day' && (
          <div>
            <Label className="text-xs">{period === 'month' ? 'Reset day of month' : 'Week starts on'}</Label>
            {period === 'month' ? (
              <Input type="number" min={1} max={28} step={1} value={resetDay} onChange={(e) => setTraffic({ reset_day: Math.min(28, Math.max(1, Math.floor(Number(e.target.value)) || 1)) })} className="px-3 py-1.5 text-sm w-24" disabled={readOnly} />
            ) : (
              <Select value={resetDay} onChange={(e) => setTraffic({ reset_day: Number(e.target.value) })} className="px-3 py-1.5 text-sm" disabled={readOnly}>
                {WEEKDAYS.map((d, i) => <option key={d} value={i + 1}>{d}</option>)}
              </Select>
            )}
          </div>
        )}
      </div>

      <div className="border-t border-line pt-3 space-y-3">
        <div className="flex items-center justify-between">
          <Label className="text-xs mb-0">
            <span className="inline-flex items-center gap-1.5">
              <span>Traffic limit</span>
              <InfoTip label="About the limit">
                Bytes through this connector's proxies in the period, both directions, counted while transfers run, so the action follows within a few seconds of the limit being reached. Enter decimal gigabytes as vendors bill them (1 GB = 1,000,000,000 bytes). Octoprox meters what passes through it; TLS overhead and how the vendor counts headers make the vendor's meter differ slightly, so set the limit a little under the plan.
              </InfoTip>
            </span>
          </Label>
          <Toggle checked={limitEnabled} onChange={(on) => { if (on) { setLimitText(String(DEFAULT_LIMIT_GB)); setTraffic({ limit_bytes: DEFAULT_LIMIT_GB * BYTES_PER_GB }) } else { setLimitText(''); setTraffic({ limit_bytes: undefined }) } }} />
        </div>
        {limitEnabled ? (
          <>
            <div className="grid grid-cols-2 gap-3">
              <div>
                <Label className="text-xs">Limit (GB per {period === 'day' ? 'day' : period === 'week' ? 'week' : 'month'})</Label>
                <Input type="number" min={0.001} step="any" value={limitText} onChange={(e) => setLimitGb(e.target.value)} className="px-3 py-1.5 text-sm" disabled={readOnly} />
                {tc.limit_bytes != null && <p className="text-xs text-fg-subtle mt-1 tabular-nums">{tc.limit_bytes.toLocaleString()} bytes</p>}
              </div>
              <div>
                <Label className="text-xs">Warn at (% of limit)</Label>
                <Input type="number" min={1} max={100} step={1} value={warnPercent} onChange={(e) => setTraffic({ warn_percent: Math.min(100, Math.max(1, Math.floor(Number(e.target.value)) || 1)) })} className="px-3 py-1.5 text-sm" disabled={readOnly} />
                {tc.limit_bytes != null && <p className="text-xs text-fg-subtle mt-1">Flagged at {formatBytesDecimal(Math.floor(tc.limit_bytes * warnPercent / 100))}</p>}
              </div>
            </div>
            <div>
              <Label className="text-xs">At the limit</Label>
              <Segmented options={(['alert', 'block', 'interrupt'] as TrafficLimitAction[]).map((a) => ({ value: a, label: ACTION_LABEL[a] }))} value={action} onChange={(a) => setTraffic({ action: a })} size="sm" className="mt-1" />
              <p className="text-xs text-fg-muted mt-1.5">{ACTION_HELP[action]}</p>
            </div>
            {action !== 'alert' && (
              <div>
                <Label className="text-xs">
                  <span className="inline-flex items-center gap-1.5">
                    <span>Status for clients</span>
                    <InfoTip label="About the status">
                      Sent when every connector that could serve a request is over its limit. 509 Bandwidth Limit Exceeded cannot be mistaken for the rate limiter's 429 or for a misconfiguration; pick 429 only for clients hard-wired to it. Either way the response carries a Proxy-Status header naming the error. Vendors do not agree here: Oxylabs answers 407, Bright Data 502, Decodo 429.
                    </InfoTip>
                  </span>
                </Label>
                <Segmented options={[{ value: '509', label: '509 Bandwidth Limit Exceeded' }, { value: '429', label: '429 Too Many Requests' }]} value={String(limitStatus)} onChange={(v) => setTraffic({ limit_status: Number(v) as TrafficLimitStatus })} size="sm" className="mt-1" />
              </div>
            )}
            {usage && usage.limit_bytes != null && (
              <p className="text-xs text-fg-muted">Used so far: <b className="font-semibold text-fg">{formatBytesDecimal(usage.total_bytes)}</b> of the saved limit ({Math.round(usage.percent ?? 0)}%).</p>
            )}
          </>
        ) : (
          <p className="text-xs text-fg-muted">No limit. Usage is still metered per period{usage ? <>: <b className="font-semibold text-fg">{formatBytesDecimal(usage.total_bytes)}</b> so far</> : ''}.</p>
        )}
      </div>

      <div className="border-t border-line pt-3 space-y-3">
        <Label className="text-xs mb-3">
          <span className="inline-flex items-center gap-1.5">
            <span>Billing</span>
            <InfoTip label="About billing">
              What you pay the vendor per decimal gigabyte. Usage is priced at display time, so past periods show the current rate. Cloud connectors can carry their egress price here.
            </InfoTip>
          </span>
        </Label>
        <div className="grid grid-cols-2 gap-3">
          <div>
            <Label className="text-xs">Price per GB</Label>
            <Input type="number" min={0} step="any" value={priceText} onChange={(e) => setPrice(e.target.value)} placeholder="e.g. 8" className="px-3 py-1.5 text-sm" disabled={readOnly} />
          </div>
          <div>
            <Label className="text-xs">Currency</Label>
            <Input type="text" maxLength={3} value={currency} onChange={(e) => setTraffic({ currency: e.target.value.toUpperCase() })} className="px-3 py-1.5 text-sm uppercase w-24" disabled={readOnly} />
          </div>
        </div>
        <p className="text-xs text-fg-muted">
          {tc.price_per_gb != null
            ? <>{tc.limit_bytes != null && <>A full period costs <b className="font-semibold text-fg">{formatMoney(tc.limit_bytes / BYTES_PER_GB * tc.price_per_gb, currency)}</b>. </>}{usage && <>Spend so far {formatMoney(usage.total_bytes / BYTES_PER_GB * tc.price_per_gb, currency)}.</>}</>
            : 'Set a price to see spend next to usage on the connector list, the Overview and the traffic split.'}
        </p>
      </div>
    </div>
  )

  // --- Provider-specific tabs and fields
  const toInstanceTypeOptions =(opts: ConnectorOptions['aws_instance_types'] | undefined): RichSelectOption[] =>
    (opts || []).map((opt) => ({ value: opt.code, label: opt.code, description: opt.description, badge: opt.architecture }))
  const toRegionOptions = (opts: ConnectorOptions['aws_regions'] | undefined): RichSelectOption[] =>
    (opts || []).map((opt) => ({ value: opt.code, label: opt.name, description: opt.code }))

  const getFieldLabel = (key: string): string => {
    const labels: Record<string, string> = {
      instance_name: 'Instance name', region: 'Region', instance_type: 'Instance type', key_pair_name: 'Key pair', security_group: 'Security group',
      project_id: 'Project ID', zone: 'Zone', machine_type: 'Machine type', network: 'Network', subnetwork: 'Subnetwork', ssh_key: 'SSH key',
      ssh_public_key: 'SSH public key', subscription_id: 'Subscription ID', num_proxies: 'Number of proxies', country_code: 'Countries', countries: 'Countries',
      session_duration_minutes: 'Session duration', location: 'Location', vm_size: 'VM size', resource_group: 'Resource group',
      vnet_name: 'Virtual network', subnet_name: 'Subnet', min_proxies: 'Min proxies', max_proxies: 'Max proxies',
      min_rotation_period_minutes: 'Min rotation (min)', max_rotation_period_minutes: 'Max rotation (min)',
    }
    return labels[key] || key.replace(/_/g, ' ').replace(/\b\w/g, (l) => l.toUpperCase())
  }

  const renderDescriptorGroup = (group: string) => {
    if (!provider) return null
    const fields = descriptorFields.filter((f) => f.group === group)
    // HTTP/3 (UDP) closes the first group's tab, for a proxy type whose provider's YAML declares a relay.
    const firstGroup = (descriptorFields[0]?.group ?? 'general') === group
    return (
      <div className="space-y-3">
        <SchemaForm
          provider={provider}
          fields={fields}
          values={formData.config}
          onChange={handleConfigChange}
          scopes={schemaScopes}
          presets={presets}
          credentialId={formData.credential_id || null}
          isEdit={isEdit}
          disabled={readOnly}
          columns={2}
        />
        {!formData.credential_id && descriptorFields.some((f) => f.options_from) && (
          <p className="text-xs text-warning bg-warning-soft p-3 rounded-lg">Select a credential to load options from the provider.</p>
        )}
        {firstGroup && udpKind === true && renderUdp()}
      </div>
    )
  }

  const renderCloudFields = () => {
    const scalingFields = ['min_proxies', 'max_proxies', 'min_rotation_period_minutes', 'max_rotation_period_minutes']
    const infraFields: Record<string, string[]> = {
      aws: ['instance_name', 'region', 'instance_type', 'key_pair_name', 'security_group', 'countries'],
      gcp: ['project_id', 'instance_name', 'zone', 'machine_type', 'network', 'countries'],
      azure: ['subscription_id', 'resource_group', 'instance_name', 'location', 'vm_size', 'vnet_name', 'subnet_name', 'ssh_public_key', 'countries'],
    }
    const requiredFields: Record<string, string[]> = {
      aws: ['instance_name', 'region', 'instance_type', 'key_pair_name', 'security_group'],
      gcp: ['project_id', 'instance_name', 'zone', 'machine_type'],
      azure: ['subscription_id', 'resource_group', 'instance_name', 'vm_size', 'ssh_public_key'],
    }
    const placeholders: Record<string, string> = {
      security_group: 'sg-xxxxxxxx', key_pair_name: 'my-key-pair', instance_name: 'proxy-instance', project_id: 'my-gcp-project',
      subscription_id: 'xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx', resource_group: 'my-resource-group', vnet_name: 'my-vnet', subnet_name: 'default', ssh_public_key: 'ssh-rsa AAAA… user@host',
    }
    const regionDropdownFields: Record<string, RichSelectOption[]> = {
      region: toRegionOptions(optionsData?.aws_regions), zone: toRegionOptions(optionsData?.gcp_zones), location: toRegionOptions(optionsData?.azure_locations),
    }
    const instanceTypeDropdownFields: Record<string, RichSelectOption[]> = {
      instance_type: toInstanceTypeOptions(optionsData?.aws_instance_types), machine_type: toInstanceTypeOptions(optionsData?.gcp_machine_types), vm_size: toInstanceTypeOptions(optionsData?.azure_vm_sizes),
    }
    const fields = activeTab === 'scaling' ? scalingFields : (infraFields[type] || [])
    const isNumber = (key: string) => scalingFields.includes(key)
    return (
      <div className="grid grid-cols-2 gap-x-3 gap-y-3">
        {fields.map((key) => {
          const regionOptions = regionDropdownFields[key]
          const instanceTypeOptions = instanceTypeDropdownFields[key]
          const required = requiredFields[type]?.includes(key) || false
          const wide = key === 'ssh_public_key' || key === 'countries'
          return (
            <div key={key} className={wide ? 'col-span-2' : ''}>
              <Label className="text-xs">
                <span className="inline-flex items-center gap-1.5">
                  <span>{getFieldLabel(key)}{required && <span className="text-danger ml-1">*</span>}</span>
                  {key === 'countries' && (
                    <InfoTip label="About countries">
                      Lets clients pick these instances with a <code className="bg-surface-raised px-1 rounded-sm">-cc-&lt;code&gt;</code> username suffix. Leave empty if the instances should not be selectable by country.
                    </InfoTip>
                  )}
                </span>
              </Label>
              {key === 'countries' ? (
                <>
                  <MultiCountryPicker options={presets.countries ?? []} value={formData.config.countries || ''} onChange={(val) => handleConfigChange('countries', val)} />
                  <p className="text-xs text-fg-muted mt-1">Optional.</p>
                </>
              ) : regionOptions && regionOptions.length > 0 ? (
                <RichSelect options={regionOptions} value={formData.config[key] || ''} onChange={(val) => handleConfigChange(key, val)} placeholder={`Select ${getFieldLabel(key).toLowerCase()}`} required={required} />
              ) : instanceTypeOptions && instanceTypeOptions.length > 0 ? (
                <RichSelect options={instanceTypeOptions} value={formData.config[key] || ''} onChange={(val) => handleConfigChange(key, val)} placeholder={`Select ${getFieldLabel(key).toLowerCase()}`} required={required} />
              ) : (
                <Input type={isNumber(key) ? 'number' : 'text'} value={formData.config[key] || ''} onChange={(e) => handleConfigChange(key, e.target.value)} className="px-3 py-1.5 text-sm" placeholder={placeholders[key] || getFieldLabel(key)} required={required} />
              )}
            </div>
          )
        })}
      </div>
    )
  }

  const renderAdvanced = () => {
    return (
      <div>
        <Label className="text-xs">Instance tags</Label>
        <p className="text-xs text-fg-muted mb-2">Key/value tags applied to created instances.</p>
        <KeyValueTagsEditor value={formData.config.tags || '{}'} onChange={(val) => handleConfigChange('tags', val)} />
      </div>
    )
  }

  const renderStaticGeneral = () => (
    <div>
      <Label className="text-xs">
        <span className="inline-flex items-center gap-1.5">
          <span>Countries</span>
          <InfoTip label="About countries">
            Where the proxies you add to this connector exit from, used for proxies whose own location is unknown. Each proxy also gets its own exit country when it is added, looked up through the proxy. Clients pick a country with a <code className="bg-surface-raised px-1 rounded-sm">-cc-&lt;code&gt;</code> username suffix.
          </InfoTip>
        </span>
      </Label>
      <MultiCountryPicker options={presets.countries ?? []} value={formData.config.countries || ''} onChange={(val) => handleConfigChange('countries', val)} disabled={readOnly} />
      <p className="text-xs text-fg-muted mt-1">Leave empty if the location is unknown or mixed.</p>
    </div>
  )

  const renderTabContent = () => {
    if (activeTab === 'routing') return renderRoutingTab()
    if (activeTab === 'rate_limiting') return renderRateLimitingTab()
    if (activeTab === 'traffic') return renderTrafficTab()
    if (type === 'static_proxy_provider' && activeTab === 'general') return renderStaticGeneral()
    if (isDescriptor) return renderDescriptorGroup(activeTab)
    if (activeTab === 'advanced') return renderAdvanced()
    if (isCloud) return renderCloudFields()
    return null
  }

  const credentialOptions: RichSelectOption[] = credentialsForType.map((c) => ({ value: c.id, label: c.name, description: `Created ${formatDate(c.created_at)}` }))
  const saving = createMutation.isPending || updateMutation.isPending
  const typeLabel = labelFor(type)

  return (
    <Inspector
      title={isEdit ? 'Edit connector' : `New ${typeLabel} connector`}
      subtitle={isEdit ? connector!.name : 'Step 2 of 2 · Configure'}
      onClose={onClose}
      onBack={!isEdit ? () => setType(null) : undefined}
      footer={canMutate && view === 'settings' ? (
        <>
          {isEdit && onDelete && <Button type="button" variant="danger-ghost" size="sm" onClick={onDelete}><Trash2 className="w-3.5 h-3.5" /> Delete</Button>}
          <span className="flex-1" />
          <Button type="button" variant="outline" size="sm" onClick={onClose}>Cancel</Button>
          <Button type="submit" form="connector-form" size="sm" disabled={saving}>{saving ? 'Saving…' : isEdit ? 'Save changes' : 'Create connector'}</Button>
        </>
      ) : undefined}
    >
      {isEdit && (
        <Tabs<EditorView>
          tabs={[{ id: 'settings', label: 'Settings' }, { id: 'history', label: 'History' }]}
          active={view}
          onChange={setView}
          reveal={viewReveal}
          className="pointer-coarse:*:min-h-11"
        />
      )}
      {/* Hidden rather than unmounted while History shows, so an edit not saved yet is still there afterwards. */}
      <div hidden={view === 'history'} className="space-y-4">
      <form id="connector-form" onSubmit={handleSubmit} className="space-y-4">
        {error && <Alert>{error}</Alert>}
        {isEdit && connector && hasError(connector) && (
          <Alert className="flex items-start gap-2 text-xs">
            <AlertTriangle className="w-3.5 h-3.5 flex-none mt-0.5" />
            <span>{connector.last_error}{connector.last_error_at && <span className="text-fg-subtle"> · {relativeTime(connector.last_error_at)}</span>}</span>
          </Alert>
        )}
        {!isEdit && <TypeCard type={type} onChange={() => setType(null)} />}

        <div className="grid grid-cols-[minmax(0,1fr)_auto] gap-3 items-end">
          <div>
            <Label className="text-xs">Connector name <span className="text-danger">*</span></Label>
            <Input type="text" value={formData.name} onChange={(e) => setFormData({ ...formData, name: e.target.value })} placeholder={`e.g. ${typeLabel} eu-west-1 fleet`} required disabled={readOnly} />
          </div>
          <label className="flex items-center gap-2 h-9 text-[13px] cursor-pointer select-none">
            <input type="checkbox" checked={formData.enabled} onChange={(e) => setFormData({ ...formData, enabled: e.target.checked })} className="w-4 h-4" disabled={readOnly} /> Enabled
          </label>
        </div>

        <div>
          <div className="flex items-center justify-between">
            <Label className="text-xs">Credential <span className="text-danger">*</span></Label>
            {canMutate && (
              <button type="button" onClick={() => setCreatingCredential(true)} className="text-xs text-primary hover:brightness-110 inline-flex items-center gap-1 mb-1">
                <Plus className="w-3 h-3" /> New credential
              </button>
            )}
          </div>
          {credentialsForType.length === 0 ? (
            <div className="text-xs text-fg-muted border border-dashed border-line-strong rounded-lg px-3 py-2.5">
              No {typeLabel} credential yet. {canMutate ? <button type="button" onClick={() => setCreatingCredential(true)} className="text-primary font-medium">Create one</button> : 'Ask an editor to add one.'}
            </div>
          ) : (
            <RichSelect options={credentialOptions} value={formData.credential_id} onChange={(v) => setFormData({ ...formData, credential_id: v })} placeholder="Select credential" required disabled={readOnly} />
          )}
        </div>

        <Tabs<ConfigTab> tabs={tabsFor(type)} active={activeTab} onChange={setActiveTab} size="sm" reveal={isEdit ? tabReveal : null} className="pointer-coarse:*:min-h-11" />
        <fieldset disabled={readOnly} className="min-h-[160px]">{renderTabContent()}</fieldset>
      </form>

      {isEdit && connector && selectedProjectId && <ConnectorTrafficSection connector={connector} projectId={selectedProjectId} canMutate={canMutate} />}

      {isEdit && connector && selectedProjectId && <ConnectorLatencySection connector={connector} projectId={selectedProjectId} />}

      {isEdit && connector && selectedProjectId && <ConnectorAccuracySection connectorId={connector.id} projectId={selectedProjectId} />}

      {isEdit && connector && (
        <InspectorSection title="Details">
          <KeyValue
            label="ID"
            value={
              <span className="flex items-center justify-end gap-1 min-w-0">
                <span className="truncate" title={connector.id}>{connector.id}</span>
                <CopyButton text={connector.id} label="Copy connector ID, as sent in X-Octoprox-Connector-Id" />
              </span>
            }
            mono
          />
          <KeyValue label="Proxies" value={<span title={describeTarget(connector)}>{connector.proxy_count}{isDynamic(connector) ? <span className="text-fg-subtle font-normal"> · dynamic sessions</span> : targetTotal(connector) != null && <span className="text-fg-subtle font-normal"> / {targetTotal(connector)}</span>}</span>} />
          {connector.target?.per_country != null && connector.target.countries.length > 0 && (
            <KeyValue label="Per country" value={<span title={connector.target.countries.join(', ')}>{connector.target.per_country} × {connector.target.countries.length}{connector.target.on_demand.length > 0 && <span className="text-fg-subtle font-normal"> ({connector.target.on_demand.length} on demand)</span>}</span>} />
          )}
          <KeyValue label="Credential type" value={typeLabel} />
          <KeyValue label="Created" value={formatDateTime(connector.created_at)} />
          <KeyValue label="Updated" value={formatDateTime(connector.updated_at)} />
        </InspectorSection>
      )}
      </div>

      {view === 'history' && connector && <EntityHistory entityType="connector" entityId={connector.id} />}
    </Inspector>
  )
}

// Key/value tag editor (AWS, Azure instance tags)
function KeyValueTagsEditor({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  const parseTags = (val: string): Array<{ key: string; value: string }> => {
    try {
      const parsed = JSON.parse(val || '{}')
      return Object.entries(parsed).map(([k, v]) => ({ key: k, value: String(v) }))
    } catch {
      return []
    }
  }
  const [tags, setTags] = useState<Array<{ key: string; value: string }>>(parseTags(value))
  const updateTags = (newTags: Array<{ key: string; value: string }>) => {
    setTags(newTags)
    const obj: Record<string, string> = {}
    newTags.forEach((t) => { if (t.key.trim()) obj[t.key.trim()] = t.value })
    onChange(JSON.stringify(obj))
  }
  return (
    <div className="space-y-2">
      {tags.map((tag, index) => (
        <div key={index} className="flex gap-2 items-center">
          <Input type="text" value={tag.key} onChange={(e) => { const n = [...tags]; n[index] = { ...n[index], key: e.target.value }; updateTags(n) }} placeholder="Key" className="flex-1 px-3 py-1.5 text-sm" />
          <Input type="text" value={tag.value} onChange={(e) => { const n = [...tags]; n[index] = { ...n[index], value: e.target.value }; updateTags(n) }} placeholder="Value" className="flex-1 px-3 py-1.5 text-sm" />
          <button type="button" onClick={() => updateTags(tags.filter((_, i) => i !== index))} className="p-1.5 text-fg-subtle hover:text-danger"><Trash2 className="w-4 h-4" /></button>
        </div>
      ))}
      <button type="button" onClick={() => updateTags([...tags, { key: '', value: '' }])} className="flex items-center gap-1 text-xs text-primary hover:brightness-110">
        <Plus className="w-3.5 h-3.5" /> Add tag
      </button>
    </div>
  )
}



/** Vendor location accuracy for one connector, from the attribution aggregates; the details are on Exit locations. */
function ConnectorAccuracySection({ connectorId, projectId }: { connectorId: string; projectId: string }) {
  const { data } = useQuery({
    queryKey: ['geo-accuracy', 'connector', connectorId],
    queryFn: () => fetchGeoAccuracy({ connector_id: connectorId, days: 30 }),
    refetchInterval: 60_000,
  })
  const { data: exitsData } = useQuery({
    queryKey: ['geo-exits', 'connector', connectorId],
    queryFn: () => fetchGeoExits({ connector_id: connectorId, days: 30 }),
    refetchInterval: 60_000,
  })
  const row = data?.connectors.find((c) => c.connector_id === connectorId)
  const exits = exitsData?.connectors.find((c) => c.connector_id === connectorId)
  if ((!row || row.country.claimed === 0) && !exits) return null
  const pct = ratePercent(row?.country.accuracy)
  const rate = (value: number | null) => (value == null ? <span className="text-fg-subtle">open</span> : <span className={rateClass(value)}>{value}%</span>)
  return (
    <InspectorSection
      title="Exit locations (30 days)"
      action={
        <GuardedLink to={`/projects/${projectId}/locations?tab=accuracy&open=${connectorId}`} className="inline-flex items-center text-xs text-primary hover:brightness-110 pointer-coarse:min-h-11">
          Details →
        </GuardedLink>
      }
    >
      {exits && <KeyValue label="Unique exit IPs" value={<span className="tabular-nums" title={coverageLabel(exits.coverage)?.title}>{exits.unique_in_window.toLocaleString()}<span className="text-fg-subtle font-normal"> / {exits.unique_total.toLocaleString()} ever</span>{coverageLabel(exits.coverage) && <span className="ml-1.5 text-[10px] uppercase tracking-wide text-warning">{coverageLabel(exits.coverage)?.text}</span>}</span>} />}
      {exits && exits.unique_total > 0 && <KeyValue label="Reused IPs" value={`${Math.round((exits.reused / exits.unique_total) * 1000) / 10}%`} />}
      {row && row.country.claimed > 0 && <KeyValue label="Exits with a vendor claim" value={row.country.claimed.toLocaleString()} />}
      {row && row.country.claimed > 0 && <KeyValue label="Country confirmed" value={pct == null ? '-' : rate(pct)} />}
      {row && row.state.claimed > 0 && <KeyValue label="State confirmed" value={<span title={`${row.state.confirmed} confirmed, ${row.state.contradicted} contradicted, ${row.state.open} open of ${row.state.claimed} asked`}>{rate(ratePercent(row.state.accuracy))}</span>} />}
      {row && row.city.claimed > 0 && <KeyValue label="City confirmed" value={<span title={`${row.city.confirmed} confirmed, ${row.city.contradicted} contradicted, ${row.city.open} open of ${row.city.claimed} asked`}>{rate(ratePercent(row.city.accuracy))}</span>} />}
      {row && row.breakdown.length > 0 && (
        <div className="pt-1.5">
          <div className="text-[11px] text-fg-muted mb-1">Where it was wrong</div>
          <MismatchSummary breakdown={row.breakdown} limit={3} />
        </div>
      )}
    </InspectorSection>
  )
}

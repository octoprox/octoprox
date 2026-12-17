// Copyright 2026 Octoprox Authors
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { isAxiosError } from 'axios'
import { ColumnDef } from '@tanstack/react-table'
import {
  AreaChart, Area, BarChart, Bar, Rectangle, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer, type BarShapeProps,
} from 'recharts'
import { ChevronDown, ChevronRight, Search, Target } from 'lucide-react'
import { HostMetrics, HostsConnector, HostsTotals, HostSeriesPoint, HISTORY_RANGES, type HostsRange } from '../api/client'
import { useDebounced } from '../hooks/useDebounced'
import { useUrlChoice, useUrlParams } from '../hooks/useUrlState'
import { formatRangeTick, rangeDomain, rangeTicks, useTimeRange } from '../contexts/TimeRangeContext'
import { useTheme } from '../contexts/ThemeContext'
import { bytesShort, bytesTick, compact, formatBytes, parseApiDate, plural } from '../utils/format'
import { DataTable, type DataTableFeatures } from './DataTable'
import { EmptyState } from './layout/Page'
import { ProviderLogo } from './ProviderLogo'
import { GuardedLink } from './RouteList'
import { Card, CardHeader, InfoTip, Input, LogoLoader, RELOADING, Reloading, Segmented, Select } from './ui'
import { cn } from '../utils/cn'

// A project's traffic over a window broken down by one name per row and connector: the Hosts page, and the Proxies
// page's By tag view.

/** How many names get a series of their own in the chart; the rest stack as one. */
export const BREAKDOWN_TOP_SERIES = 8
/** How many names the table loads; the header says when there are more and search reaches them. */
export const BREAKDOWN_TABLE_LIMIT = 500

const METRICS = ['requests', 'bytes'] as const
type Metric = (typeof METRICS)[number]
const METRIC_OPTIONS: { value: Metric; label: string }[] = [
  { value: 'requests', label: 'Requests' },
  { value: 'bytes', label: 'Data' },
]

// One hue per series position, fixed so the chart, the bars and the table dots agree.
const SERIES_COLORS = ['#2563eb', '#16a34a', '#ea580c', '#9333ea', '#0d9488', '#db2777', '#ca8a04', '#0ea5e9', '#dc2626', '#4f46e5', '#65a30d', '#f97316']
const OVERFLOW_COLOR = '#94a3b8'

/** One row of a breakdown: a host or a tag, with its traffic and its split by connector. */
export interface BreakdownRow extends Omit<HostMetrics, 'host'> {
  name: string
}

/** The window's totals over every name that matched. */
export interface BreakdownTotals extends Omit<HostsTotals, 'host_count'> {
  count: number
}

/** One name's traffic over time; the folded rest is the one named by ``overflow``. */
export interface BreakdownSeries {
  name: string
  points: HostSeriesPoint[]
}

/** What a breakdown view keeps in the address: the time range, the connector, the metric and the applied search. */
export interface BreakdownState {
  range: HostsRange
  setRange: (range: HostsRange) => void
  connectorId: string
  setConnectorId: (connectorId: string) => void
  metric: Metric
  setMetric: (metric: Metric) => void
  search: string
  setSearch: (search: string) => void
  debouncedSearch: string
}

/** The breakdown view's state, in the address so a link opens the same view. */
export function useBreakdownState(): BreakdownState {
  const [range, setRange] = useTimeRange(HISTORY_RANGES)
  const [params, setUrl] = useUrlParams()
  const connectorId = params.get('connector') ?? ''
  const [metric, setMetric] = useUrlChoice('metric', METRICS, 'requests')
  const urlSearch = params.get('search') ?? ''
  const [search, setSearch] = useState(urlSearch)
  const debouncedSearch = useDebounced(search.trim(), 300)
  // What the box last wrote, so the address catching up with it later, while more is typed, is not taken for a change.
  const written = useRef(urlSearch)
  useEffect(() => {
    written.current = debouncedSearch
    setUrl({ search: debouncedSearch || null })
  }, [debouncedSearch, setUrl])
  // A link or the sidebar changing the address's search puts it in the box.
  useEffect(() => {
    if (urlSearch === written.current) return
    written.current = urlSearch
    setSearch(urlSearch)
  }, [urlSearch])
  return {
    range, setRange, connectorId, setConnectorId: (id) => setUrl({ connector: id || null }), metric, setMetric,
    search, setSearch, debouncedSearch,
  }
}

/** A connector the project no longer has answers 404, which no retry changes. */
export const notFound = (error: unknown) => isAxiosError(error) && error.response?.status === 404
export const retryUnlessNotFound = (failures: number, error: unknown) => !notFound(error) && failures < 3

/** The connector select (when there is a choice) and the time range, for the page's actions. */
export function BreakdownFilters({ state, connectors }: { state: BreakdownState; connectors: HostsConnector[] }) {
  return (
    <>
      {/* With one connector there is nothing to pick, unless a link picked it: then it is the way back to all. */}
      {(connectors.length > 1 || (state.connectorId && connectors.length > 0)) && (
        <Select value={state.connectorId} onChange={(e) => state.setConnectorId(e.target.value)} className="w-auto py-1.5 text-[13px]" aria-label="Connector">
          <option value="">All connectors</option>
          {connectors.map((c) => (
            <option key={c.connector_id} value={c.connector_id}>{c.name}{c.enabled ? '' : ' (disabled)'}</option>
          ))}
        </Select>
      )}
      <Segmented options={HISTORY_RANGES.map((r) => ({ value: r, label: r }))} value={state.range} onChange={state.setRange} />
    </>
  )
}

function formatShare(v: number): string {
  if (v === 0) return '0%'
  if (v < 1) return '<1%'
  return `${v < 10 ? v.toFixed(1) : Math.round(v)}%`
}

type ChartPoint = { time: number } & Record<string, number>

/**
 * Recharts reads a dataKey as a lodash path, so "shop.example.com" would be
 * looked up as nested fields. Series are keyed by position instead; the name
 * travels as the series name.
 */
const seriesKey = (index: number) => `s${index}`

/** Series by position, one row per bucket, so the areas stack. */
function buildChartData(series: BreakdownSeries[] | undefined, metric: Metric): ChartPoint[] {
  if (!series || series.length === 0) return []
  const byTime = new Map<number, ChartPoint>()
  series.forEach((s, index) => {
    for (const point of s.points) {
      const time = parseApiDate(point.timestamp)?.getTime() ?? 0
      const row = byTime.get(time) ?? ({ time } as ChartPoint)
      row[seriesKey(index)] = metric === 'requests' ? point.request_count : point.bytes_sent + point.bytes_received
      byTime.set(time, row)
    }
  })
  return [...byTime.values()].sort((a, b) => a.time - b.time)
}

export function TrafficBreakdown({
  noun, state, rows, totals, connectors, series, overflow, overflowTitle, rowsReloading, seriesReloading, seriesUpdatedAt,
  pending, empty, note, linkOf, connectorLinkOf,
}: {
  /** What one row is, and many: host and hosts, tag and tags. */
  noun: { one: string; many: string }
  state: BreakdownState
  rows: BreakdownRow[]
  totals: BreakdownTotals | undefined
  connectors: HostsConnector[]
  series: BreakdownSeries[] | undefined
  /** The name the rest is folded into, in the chart and (for hosts past a ceiling) the table. */
  overflow: string
  /** Why a folded row exists, on its name in the table. */
  overflowTitle?: string
  rowsReloading: boolean
  seriesReloading: boolean
  seriesUpdatedAt: number
  /** Whether either query has yet to answer for the first time. */
  pending: boolean
  empty: { title: string; description: ReactNode }
  /** What the table's header says about counting. */
  note: ReactNode
  /** Where a row's name leads, when it leads anywhere. */
  linkOf?: (name: string) => string
  connectorLinkOf: (connectorId: string) => string
}) {
  const { isDark } = useTheme()
  const { range, metric, setMetric, search, setSearch, debouncedSearch, connectorId } = state
  const otherLabel = `other ${noun.many}`
  const connectorName = useMemo(() => new Map(connectors.map((c) => [c.connector_id, c])), [connectors])

  // Colours follow the chart's series order, so a name is the same colour everywhere on the page.
  const colorOf = useMemo(() => {
    const map = new Map<string, string>()
    series?.forEach((s, i) => {
      map.set(s.name, s.name === overflow ? OVERFLOW_COLOR : SERIES_COLORS[i % SERIES_COLORS.length])
    })
    return (name: string) => map.get(name) ?? (name === overflow ? OVERFLOW_COLOR : undefined)
  }, [series, overflow])

  const chartData = useMemo(() => buildChartData(series, metric), [series, metric])
  const seriesNames = useMemo(() => series?.map((s) => s.name) ?? [], [series])
  // Anchored to when the data arrived, so every refetch moves the axis with the window.
  const timeDomain = useMemo(() => rangeDomain(range, seriesUpdatedAt), [range, seriesUpdatedAt])
  const timeTicks = useMemo(() => rangeTicks(range, timeDomain), [range, timeDomain])
  const labelOf = (name: string) => (name === overflow ? otherLabel : name)

  // The busiest names as bars, from the same (search-narrowed) list as the table and
  // the totals, so the three agree; the header names the search when one is on.
  const topBars = useMemo(() => {
    const ranked = [...rows]
      .map((r) => ({ name: r.name, value: metric === 'requests' ? r.request_count : r.bytes_sent + r.bytes_received, share: metric === 'requests' ? r.request_share : r.bytes_share }))
      .sort((a, b) => b.value - a.value)
    return ranked.slice(0, 10)
  }, [rows, metric])

  const gridColor = isDark ? '#374151' : '#e5e7eb'
  const tickColor = '#9ca3af'
  const tooltipStyle = isDark
    ? { backgroundColor: '#1f2937', border: '1px solid #374151', color: '#f3f4f6', borderRadius: 8, fontSize: 12 }
    : { borderRadius: 8, fontSize: 12, border: '1px solid #e5e7eb' }
  const formatMetric = (v: number) => (metric === 'requests' ? v.toLocaleString() : formatBytes(v))
  const Noun = noun.many.charAt(0).toUpperCase() + noun.many.slice(1)

  const columns = useMemo<ColumnDef<DataTableFeatures, BreakdownRow, any>[]>(() => [
    {
      accessorKey: 'name',
      header: noun.one.charAt(0).toUpperCase() + noun.one.slice(1),
      cell: ({ row, getValue }) => {
        const name = getValue<string>()
        const color = colorOf(name)
        const isOverflow = name === overflow
        return (
          <span className="flex items-center gap-2 min-w-0">
            <button
              type="button"
              onClick={() => row.toggleExpanded()}
              className="p-0.5 -m-0.5 rounded-sm text-fg-subtle hover:text-fg flex-none"
              aria-label={row.getIsExpanded() ? 'Hide connectors' : 'Show connectors'}
              title={`${row.original.connectors.length} ${plural(row.original.connectors.length, 'connector', 'connectors')}`}
            >
              {row.getIsExpanded() ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
            </button>
            <span className="w-2 h-2 rounded-full flex-none" style={{ background: color ?? 'transparent', boxShadow: color ? undefined : 'inset 0 0 0 1px var(--color-line-strong)' }} />
            {isOverflow ? (
              <span className="truncate text-fg-muted italic" title={overflowTitle}>{otherLabel}</span>
            ) : linkOf ? (
              <GuardedLink to={linkOf(name)} className="truncate font-medium text-primary hover:brightness-110" title={`Show the ${noun.one}'s proxies`}>{name}</GuardedLink>
            ) : (
              <span className="truncate font-medium" title={name}>{name}</span>
            )}
            {row.original.connectors.length > 1 && (
              <span className="text-[11px] text-fg-subtle flex-none tabular-nums">{row.original.connectors.length} conn.</span>
            )}
          </span>
        )
      },
    },
    { accessorKey: 'request_count', header: 'Requests', size: 100, meta: { align: 'right' as const }, cell: ({ getValue }) => getValue<number>().toLocaleString() },
    {
      id: 'success_rate',
      accessorFn: (row: BreakdownRow) => (row.request_count > 0 ? (row.success_count / row.request_count) * 100 : -1),
      header: 'Success',
      size: 90,
      meta: { align: 'right' as const },
      cell: ({ getValue }) => {
        const rate = getValue<number>()
        if (rate < 0) return <span className="text-fg-subtle">-</span>
        return <span className={rate < 90 ? 'text-danger' : ''}>{rate.toFixed(1)}%</span>
      },
    },
    {
      accessorKey: 'failure_count',
      header: 'Failed',
      size: 90,
      meta: { align: 'right' as const },
      cell: ({ getValue }) => {
        const n = getValue<number>()
        return n > 0 ? <span className="text-danger">{n.toLocaleString()}</span> : <span className="text-fg-subtle">0</span>
      },
    },
    { accessorKey: 'bytes_sent', header: 'Sent', size: 100, meta: { align: 'right' as const }, cell: ({ getValue }) => <span className="text-fg-muted">{formatBytes(getValue<number>())}</span> },
    { accessorKey: 'bytes_received', header: 'Received', size: 110, meta: { align: 'right' as const }, cell: ({ getValue }) => <span className="text-fg-muted">{formatBytes(getValue<number>())}</span> },
    {
      id: 'bytes_total',
      accessorFn: (row: BreakdownRow) => row.bytes_sent + row.bytes_received,
      header: 'Total',
      size: 110,
      meta: { align: 'right' as const },
      cell: ({ getValue }) => formatBytes(getValue<number>()),
    },
    {
      accessorKey: 'avg_latency_ms',
      header: 'Latency',
      size: 90,
      meta: { align: 'right' as const },
      cell: ({ getValue, row }) => (row.original.success_count > 0 ? `${Math.round(getValue<number>()).toLocaleString()} ms` : '-'),
    },
    {
      id: 'share',
      accessorFn: (row: BreakdownRow) => (metric === 'requests' ? row.request_share : row.bytes_share),
      header: () => (
        <span className="inline-flex items-center gap-1">
          Share
          <InfoTip>Of the window's {metric === 'requests' ? 'requests' : 'bytes, both directions'}, across every {noun.one} that matched the filters.</InfoTip>
        </span>
      ),
      size: 130,
      meta: { align: 'right' as const },
      cell: ({ getValue, row }) => {
        const share = getValue<number>()
        return (
          <span className="inline-flex items-center justify-end gap-2 tabular-nums">
            <span className="w-14 h-1.5 rounded-full bg-primary-soft overflow-hidden inline-block flex-none">
              <span className="block h-full rounded-full" style={{ width: `${Math.min(100, share)}%`, background: colorOf(row.original.name) ?? 'var(--color-primary)' }} />
            </span>
            {formatShare(share)}
          </span>
        )
      },
    },
  ], [colorOf, metric, overflow, overflowTitle, otherLabel, linkOf, noun.one])

  const nothingYet = totals?.count === 0 && !debouncedSearch && !connectorId
  // Until both queries have answered once, with data or an error, the view cannot tell the empty state from the
  // charts and table, and shows neither. Later loads keep the view, so the search box stays where it is typed in.
  const [answered, setAnswered] = useState(false)
  useEffect(() => { if (!pending) setAnswered(true) }, [pending])
  const firstLoad = !answered && pending
  const transferred = totals ? totals.bytes_sent + totals.bytes_received : 0
  const failureRate = totals && totals.request_count > 0 ? (totals.failure_count / totals.request_count) * 100 : null

  return (
    <>
      {/* KPI row */}
      <Card className={cn('grid grid-cols-2 @lg:grid-cols-3 @4xl:grid-cols-5 gap-px bg-line overflow-hidden *:bg-surface', rowsReloading && RELOADING)}>
        <Kpi label={Noun} value={totals ? totals.count.toLocaleString() : '-'} sub={`in the last ${range}`} />
        <Kpi label="Requests" value={totals ? compact(totals.request_count) : '-'} sub={totals && totals.request_count > 0 ? `${compact(totals.success_count)} ok` : undefined} />
        <Kpi label="Failure rate" value={failureRate == null ? '-' : `${failureRate.toFixed(1)}%`} sub={totals && totals.failure_count > 0 ? `${compact(totals.failure_count)} failed` : undefined} tone={failureRate != null && failureRate >= 10 ? 'danger' : undefined} />
        <Kpi label="Data transferred" value={totals ? bytesShort(transferred) : '-'} sub={totals ? `${bytesShort(totals.bytes_sent)} sent · ${bytesShort(totals.bytes_received)} received` : undefined} />
        {/* At two or three columns the fifth tile takes the rest of the last row, so no empty cell shows. */}
        <Kpi label="Avg latency" value={totals && totals.success_count > 0 ? `${Math.round(totals.avg_latency_ms)} ms` : '-'} sub="to the upstream proxy" className="col-span-2 @4xl:col-span-1" />
      </Card>

      {firstLoad ? (
        <LogoLoader className="py-10" />
      ) : nothingYet ? (
        <EmptyState icon={<Target />} title={empty.title} reloading={rowsReloading} description={empty.description} />
      ) : (
        <>
          {/* Each card dims for its own query: a search narrows the bars, not the history. */}
          <div className="grid grid-cols-1 @4xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)] gap-4 items-stretch">
            {/* Busiest names over time, stacked */}
            <Reloading active={seriesReloading} className="h-full">
              <Card className="p-4 min-w-0 h-full">
                <CardHeader
                  title={<>{metric === 'requests' ? 'Requests' : 'Data'} over time <span className="text-fg-subtle font-normal">· top {Math.min(BREAKDOWN_TOP_SERIES, seriesNames.filter((n) => n !== overflow).length)} {noun.many}</span></>}
                  action={<Segmented options={METRIC_OPTIONS} value={metric} onChange={setMetric} size="sm" />}
                  className="mb-2"
                />
                {chartData.length === 0 ? (
                  <p className="text-fg-subtle text-sm text-center h-[260px] flex items-center justify-center">No data for this time range</p>
                ) : (
                  <ResponsiveContainer width="100%" height={260}>
                    <AreaChart data={chartData} margin={{ top: 8, right: 8, left: metric === 'bytes' ? 4 : -12, bottom: 0 }} aria-label={`${metric === 'requests' ? 'Requests' : 'Data'} over time`}>
                      <CartesianGrid strokeDasharray="2 4" stroke={gridColor} vertical={false} />
                      <XAxis dataKey="time" type="number" scale="time" domain={timeDomain} ticks={timeTicks} tickFormatter={(v: number) => formatRangeTick(v, range)} tick={{ fontSize: 11, fill: tickColor }} axisLine={false} tickLine={false} minTickGap={48} />
                      <YAxis allowDecimals={false} tick={{ fontSize: 11, fill: tickColor }} axisLine={false} tickLine={false} tickFormatter={(v: number) => (metric === 'requests' ? compact(v) : bytesTick(v))} width={metric === 'bytes' ? 64 : undefined} />
                      <Tooltip
                        labelFormatter={(v) => new Date(Number(v)).toLocaleString()}
                        formatter={(v, name) => [formatMetric(Number(v)), labelOf(String(name))]}
                        contentStyle={tooltipStyle}
                        itemSorter={(item) => -(item.value as number)}
                      />
                      {seriesNames.map((name, index) => ({ name, index })).reverse().map(({ name, index }) => (
                        <Area
                          key={name}
                          type="monotone"
                          dataKey={seriesKey(index)}
                          name={name}
                          stackId="breakdown"
                          stroke={colorOf(name)}
                          strokeWidth={1.5}
                          fill={colorOf(name)}
                          fillOpacity={name === overflow ? 0.25 : 0.45}
                        />
                      ))}
                    </AreaChart>
                  </ResponsiveContainer>
                )}
                <div className="flex items-center flex-wrap gap-x-3 gap-y-1 text-[11px] text-fg-muted mt-2">
                  {seriesNames.map((name) => (
                    <span key={name} className="inline-flex items-center gap-1.5 min-w-0">
                      <span className="inline-block w-2.5 h-2.5 rounded-xs flex-none" style={{ background: colorOf(name) }} />
                      <span className="truncate max-w-[200px]">{labelOf(name)}</span>
                    </span>
                  ))}
                </div>
              </Card>
            </Reloading>

            {/* Top names as bars */}
            <Reloading active={rowsReloading} className="h-full">
              <Card className="p-4 min-w-0 flex flex-col h-full">
                <CardHeader
                  title={<>Top {noun.many} <span className="text-fg-subtle font-normal">· by {metric === 'requests' ? 'requests' : 'data'}</span></>}
                  action={debouncedSearch ? <span className="text-xs text-fg-muted">matching "{debouncedSearch}"</span> : undefined}
                  className="mb-2"
                />
                {topBars.length === 0 ? (
                  <p className="text-fg-subtle text-sm text-center flex-1 min-h-[200px] flex items-center justify-center">No {noun.many}</p>
                ) : (
                  <ResponsiveContainer width="100%" height={Math.max(200, topBars.length * 28 + 20)}>
                    <BarChart data={topBars} layout="vertical" margin={{ top: 4, right: 48, left: 4, bottom: 0 }} barCategoryGap={6} aria-label={`Top ${noun.many} by ${metric === 'requests' ? 'requests' : 'data'}`}>
                      <CartesianGrid strokeDasharray="2 4" stroke={gridColor} horizontal={false} />
                      <XAxis type="number" tick={{ fontSize: 10, fill: tickColor }} axisLine={false} tickLine={false} tickFormatter={(v: number) => (metric === 'requests' ? compact(v) : bytesShort(v))} />
                      <YAxis type="category" dataKey="name" width={150} tick={{ fontSize: 11, fill: isDark ? '#d1d5db' : '#374151' }} axisLine={false} tickLine={false} tickFormatter={(v: string) => (v === overflow ? otherLabel : v.length > 24 ? `${v.slice(0, 23)}…` : v)} />
                      <Tooltip
                        cursor={{ fill: isDark ? 'rgba(255,255,255,0.04)' : 'rgba(0,0,0,0.04)' }}
                        formatter={(v, _name, item) => [`${formatMetric(Number(v))} · ${formatShare(item.payload?.share ?? 0)}`, metric === 'requests' ? 'Requests' : 'Data']}
                        labelFormatter={(v) => labelOf(String(v))}
                        contentStyle={tooltipStyle}
                      />
                      <Bar
                        dataKey="value"
                        radius={[0, 4, 4, 0]}
                        label={{ position: 'right', fontSize: 10, fill: tickColor, formatter: (v) => (metric === 'requests' ? compact(Number(v)) : bytesShort(Number(v))) }}
                        // A name outside the charted top few is part of the folded rest there, so it takes that grey.
                        shape={(props: BarShapeProps) => <Rectangle {...props} fill={colorOf(props.payload.name) ?? OVERFLOW_COLOR} />}
                      />
                    </BarChart>
                  </ResponsiveContainer>
                )}
              </Card>
            </Reloading>
          </div>

          {/* The table: every name in the window, expandable to its connectors */}
          <div className="flex items-center justify-between gap-3 flex-wrap">
            <div className="relative w-full max-w-xs">
              <Search className="w-3.5 h-3.5 text-fg-subtle absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
              <Input value={search} onChange={(e) => setSearch(e.target.value)} placeholder={`Search ${noun.many}…`} className="pl-8 py-1.5 text-[13px]" aria-label={`Search ${noun.many}`} />
            </div>
            <p className="text-xs text-fg-muted">
              {totals && totals.count > rows.length && (
                <>Showing the {rows.length.toLocaleString()} busiest of {totals.count.toLocaleString()} {noun.many}; search to reach the rest. </>
              )}
              {note}
            </p>
          </div>
          <DataTable
            columns={columns}
            data={rows}
            getRowId={(row) => row.name}
            defaultPageSize={25}
            reloading={rowsReloading}
            emptyMessage={debouncedSearch ? `No ${noun.many} match "${debouncedSearch}" in the last ${range}.` : `No requests in the last ${range}.`}
            renderExpandedRow={(row) => (
              <ConnectorBreakdown row={row} noun={noun.one} nameOf={(id) => connectorName.get(id)} linkOf={connectorLinkOf} />
            )}
          />
        </>
      )}
    </>
  )
}

/** A row's traffic split by the connector that carried it, under it. */
function ConnectorBreakdown({ row, noun, nameOf, linkOf }: {
  row: BreakdownRow
  noun: string
  nameOf: (connectorId: string) => HostsConnector | undefined
  linkOf: (connectorId: string) => string
}) {
  const total = row.request_count || 1
  const ofThis = `Of this ${noun}`
  return (
    <div className="bg-surface-raised/40 border-t border-line px-3 py-2 @container">
      <div className="hidden @xl:grid grid-cols-[minmax(0,2fr)_repeat(6,minmax(0,1fr))] gap-x-3 px-1.5 text-[11px] text-fg-subtle mb-1">
        <span>Connector</span>
        <span className="text-right">Requests</span>
        <span className="text-right">Success</span>
        <span className="text-right">Sent</span>
        <span className="text-right">Received</span>
        <span className="text-right">Latency</span>
        <span className="text-right">{ofThis}</span>
      </div>
      {row.connectors.map((part) => {
        const connector = nameOf(part.connector_id)
        const name = part.name ?? connector?.name
        const rate = part.request_count > 0 ? (part.success_count / part.request_count) * 100 : null
        const share = (part.request_count / total) * 100
        const cells = (
          <>
            <span className="flex items-center gap-2 min-w-0">
              <ProviderLogo type={part.credential_type ?? connector?.credential_type} className="w-4 h-4 text-[16px] flex-none" />
              {name ? <span className="truncate">{name}</span> : <span className="truncate text-fg-subtle italic">deleted connector</span>}
              {connector && !connector.enabled && <span className="text-fg-subtle text-[11px] flex-none">disabled</span>}
            </span>
            <span className="tabular-nums text-right">{part.request_count.toLocaleString()}</span>
            <span className="col-span-2 @xl:col-span-1 flex @xl:block items-center flex-wrap gap-x-3 text-fg-muted tabular-nums @xl:text-right">
              <span><span className="text-fg-subtle @xl:hidden">Success </span>{rate == null ? '-' : <span className={rate < 90 ? 'text-danger' : ''}>{rate.toFixed(1)}%</span>}</span>
              <span className="@xl:hidden"><span className="text-fg-subtle">Sent </span>{formatBytes(part.bytes_sent)}</span>
              <span className="@xl:hidden"><span className="text-fg-subtle">Received </span>{formatBytes(part.bytes_received)}</span>
              <span className="@xl:hidden"><span className="text-fg-subtle">Latency </span>{part.success_count > 0 ? `${Math.round(part.avg_latency_ms)} ms` : '-'}</span>
              <span className="@xl:hidden"><span className="text-fg-subtle">{ofThis} </span>{formatShare(share)}</span>
            </span>
            <span className="hidden @xl:block tabular-nums text-right text-fg-muted">{formatBytes(part.bytes_sent)}</span>
            <span className="hidden @xl:block tabular-nums text-right text-fg-muted">{formatBytes(part.bytes_received)}</span>
            <span className="hidden @xl:block tabular-nums text-right text-fg-muted">{part.success_count > 0 ? `${Math.round(part.avg_latency_ms)} ms` : '-'}</span>
            <span className="hidden @xl:inline-flex items-center justify-end gap-2 tabular-nums text-fg-muted">
              <span className="w-10 h-1 rounded-full bg-primary-soft overflow-hidden inline-block flex-none">
                <span className="block h-full rounded-full bg-primary" style={{ width: `${Math.min(100, share)}%` }} />
              </span>
              {formatShare(share)}
            </span>
          </>
        )
        const classes = 'w-full grid grid-cols-[minmax(0,1fr)_auto] @xl:grid-cols-[minmax(0,2fr)_repeat(6,minmax(0,1fr))] items-center gap-x-3 gap-y-0.5 py-1.5 @xl:py-0 @xl:h-8 pointer-coarse:min-h-11 px-1.5 rounded-md text-[12.5px] text-left'
        // A deleted connector has no inspector to open.
        return name
          ? <GuardedLink key={part.connector_id} to={linkOf(part.connector_id)} className={cn(classes, 'hover:bg-surface-raised transition-colors')}>{cells}</GuardedLink>
          : <div key={part.connector_id} className={classes}>{cells}</div>
      })}
    </div>
  )
}

function Kpi({ label, value, sub, tone, className }: { label: string; value: string; sub?: string; tone?: 'danger'; className?: string }) {
  return (
    <div className={cn('px-3 py-2.5 @lg:px-4 @lg:py-3 flex flex-col gap-1 min-w-0', className)}>
      <div className="text-xs text-fg-muted truncate">{label}</div>
      <div className={`text-[17px] leading-6 @lg:text-[21px] @lg:leading-7 font-semibold tabular-nums truncate ${tone === 'danger' ? 'text-danger' : ''}`} title={value}>{value}</div>
      {sub && <div className="text-[11px] text-fg-subtle truncate">{sub}</div>}
    </div>
  )
}

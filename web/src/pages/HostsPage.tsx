// Copyright 2026 Octoprox Authors
// SPDX-License-Identifier: Apache-2.0

import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { fetchProjectHostMetrics, fetchProjectHostHistory } from '../api/client'
import { useProject } from '../contexts/ProjectContext'
import { useDropGone } from '../hooks/useUrlState'
import { Page } from '../components/layout/Page'
import {
  BREAKDOWN_TABLE_LIMIT, BREAKDOWN_TOP_SERIES, BreakdownFilters, TrafficBreakdown, notFound, retryUnlessNotFound, useBreakdownState,
} from '../components/TrafficBreakdown'
import { Alert } from '../components/ui'

export default function HostsPage() {
  const { selectedProjectId, selectedProject } = useProject()
  const state = useBreakdownState()
  const { range, connectorId, debouncedSearch } = state

  const { data, isPending, isPlaceholderData, isError, error } = useQuery({
    queryKey: ['host-metrics', selectedProjectId, range, connectorId, debouncedSearch],
    queryFn: () => fetchProjectHostMetrics(selectedProjectId!, { range, connectorId: connectorId || null, search: debouncedSearch || undefined, limit: BREAKDOWN_TABLE_LIMIT }),
    enabled: !!selectedProjectId,
    refetchInterval: 30000,
    placeholderData: (previous) => previous,
    retry: retryUnlessNotFound,
  })
  const { data: history, dataUpdatedAt: historyUpdatedAt, isPending: historyPending, isPlaceholderData: historyReloading } = useQuery({
    queryKey: ['host-history', selectedProjectId, range, connectorId],
    queryFn: () => fetchProjectHostHistory(selectedProjectId!, { range, connectorId: connectorId || null, top: BREAKDOWN_TOP_SERIES }),
    enabled: !!selectedProjectId,
    refetchInterval: 60000,
    placeholderData: (previous) => previous,
    retry: retryUnlessNotFound,
  })
  useDropGone('connector', !!connectorId && isError && notFound(error), 'That connector no longer exists.')

  const connectors = data?.connectors ?? []
  const rows = useMemo(() => (data?.hosts ?? []).map(({ host, ...rest }) => ({ name: host, ...rest })), [data])
  const totals = useMemo(() => {
    if (!data) return undefined
    const { host_count, ...rest } = data.totals
    return { count: host_count, ...rest }
  }, [data])
  const series = useMemo(() => history?.series.map((s) => ({ name: s.host, points: s.points })), [history])

  return (
    <Page
      title="Hosts"
      subtitle={selectedProject ? `Where ${selectedProject.name} sends its traffic, by destination host and connector` : undefined}
      count={totals ? totals.count : undefined}
      actions={<BreakdownFilters state={state} connectors={connectors} />}
    >
      {data && !data.enabled && (
        <Alert variant="warning">
          Per-host counting is switched off (<code className="font-mono text-xs">metrics.hosts.enabled</code>), so nothing new is recorded here. What is shown is history from before it was turned off.
        </Alert>
      )}
      {isError && (
        <Alert variant="error">Could not load the host metrics{error instanceof Error && error.message ? `: ${error.message}` : ''}.</Alert>
      )}
      <TrafficBreakdown
        noun={{ one: 'host', many: 'hosts' }}
        state={state}
        rows={rows}
        totals={totals}
        connectors={connectors}
        series={series}
        overflow={data?.overflow_host ?? '(other)'}
        overflowTitle="Hosts beyond the configured ceiling, folded together. Raise or clear metrics.hosts.max_hosts to name them."
        rowsReloading={isPlaceholderData}
        seriesReloading={historyReloading}
        seriesUpdatedAt={historyUpdatedAt}
        pending={isPending || historyPending}
        empty={{
          title: 'No requests recorded yet',
          description: <>Hosts appear here once requests go through the project's proxies. The numbers come from flushed history, so a request shows up within a minute or so of completing.</>,
        }}
        note={<>A request is one CONNECT tunnel or one plain HTTP exchange; bytes are exact. <a href="https://www.octoprox.com/metrics" target="_blank" rel="noreferrer" className="text-primary hover:brightness-110">How counting works →</a></>}
        connectorLinkOf={(id) => `/projects/${selectedProjectId}/connectors?open=${id}`}
      />
    </Page>
  )
}

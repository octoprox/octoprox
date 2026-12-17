// Copyright 2026 Octoprox Authors
// SPDX-License-Identifier: Apache-2.0

import { useMemo, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { fetchProjectTagMetrics, fetchProjectTagHistory } from '../api/client'
import { useProject } from '../contexts/ProjectContext'
import { useDropGone } from '../hooks/useUrlState'
import { Page } from '../components/layout/Page'
import {
  BREAKDOWN_TABLE_LIMIT, BREAKDOWN_TOP_SERIES, BreakdownFilters, TrafficBreakdown, notFound, retryUnlessNotFound, useBreakdownState,
} from '../components/TrafficBreakdown'
import { Alert } from '../components/ui'

/** The Proxies page's By tag view: the project's traffic by proxy tag and connector, laid out like the Hosts page. */
export function ProxyTagsView({ switcher }: { switcher: ReactNode }) {
  const { selectedProjectId, selectedProject } = useProject()
  const state = useBreakdownState()
  const { range, connectorId, debouncedSearch } = state

  const { data, isPending, isPlaceholderData, isError, error } = useQuery({
    queryKey: ['tag-metrics', selectedProjectId, range, connectorId, debouncedSearch],
    queryFn: () => fetchProjectTagMetrics(selectedProjectId!, { range, connectorId: connectorId || null, search: debouncedSearch || undefined, limit: BREAKDOWN_TABLE_LIMIT }),
    enabled: !!selectedProjectId,
    refetchInterval: 30000,
    placeholderData: (previous) => previous,
    retry: retryUnlessNotFound,
  })
  const { data: history, dataUpdatedAt: historyUpdatedAt, isPending: historyPending, isPlaceholderData: historyReloading } = useQuery({
    queryKey: ['tag-history', selectedProjectId, range, connectorId],
    queryFn: () => fetchProjectTagHistory(selectedProjectId!, { range, connectorId: connectorId || null, top: BREAKDOWN_TOP_SERIES }),
    enabled: !!selectedProjectId,
    refetchInterval: 60000,
    placeholderData: (previous) => previous,
    retry: retryUnlessNotFound,
  })
  useDropGone('connector', !!connectorId && isError && notFound(error), 'That connector no longer exists.')

  const connectors = data?.connectors ?? []
  const rows = useMemo(() => (data?.tags ?? []).map(({ tag, ...rest }) => ({ name: tag, ...rest })), [data])
  const totals = useMemo(() => {
    if (!data) return undefined
    const { tag_count, ...rest } = data.totals
    return { count: tag_count, ...rest }
  }, [data])
  const series = useMemo(() => history?.series.map((s) => ({ name: s.tag, points: s.points })), [history])

  return (
    <Page
      title="Proxies"
      subtitle={selectedProject ? `${selectedProject.name}'s traffic by proxy tag and connector` : undefined}
      actions={<>{switcher}<BreakdownFilters state={state} connectors={connectors} /></>}
    >
      {isError && (
        <Alert variant="error">Could not load the tag metrics{error instanceof Error && error.message ? `: ${error.message}` : ''}.</Alert>
      )}
      <TrafficBreakdown
        noun={{ one: 'tag', many: 'tags' }}
        state={state}
        rows={rows}
        totals={totals}
        connectors={connectors}
        series={series}
        overflow={history?.overflow_tag ?? ''}
        rowsReloading={isPlaceholderData}
        seriesReloading={historyReloading}
        seriesUpdatedAt={historyUpdatedAt}
        pending={isPending || historyPending}
        empty={{
          title: 'No tagged traffic yet',
          description: <>A request counts on each tag of the proxy it went through. Tag proxies in the List view, and their traffic shows here from then on, within a minute or so.</>,
        }}
        note={<>A request through a proxy with several tags counts on each of them, so the tags can add up to more than the project's traffic.</>}
        linkOf={(tag) => `/projects/${selectedProjectId}/proxies?${new URLSearchParams({ tag })}`}
        connectorLinkOf={(id) => `/projects/${selectedProjectId}/connectors?open=${id}`}
      />
    </Page>
  )
}

// Copyright 2026 Octoprox Authors
// SPDX-License-Identifier: Apache-2.0

import type { ConnectorExits } from '../../api/client'
import { KeyValue } from '../ui'
import { coverageLabel } from './coverage'

/**
 * A connector's exit IPs as inspector rows. A pool of fixed exits shows the IPs its proxies hold now and how many are
 * new in the window, and duplicates only when two proxies hold one IP: reuse counts the hand-outs of a rotating pool,
 * which a fixed pool only makes when a proxy is recreated for an IP it had before. `coverage` tags a dynamic
 * connector's count when only part of its traffic is observed.
 */
export function ExitCounts({ exits, days, coverage = false }: { exits: ConnectorExits; days: number; coverage?: boolean }) {
  const { pool } = exits
  if (pool) {
    return (
      <>
        <KeyValue
          label="Exit IPs"
          value={
            <span className="tabular-nums" title={`${exits.unique_total.toLocaleString()} distinct exit IPs ever`}>
              {pool.ips.toLocaleString()}
              <span className="text-fg-subtle font-normal"> now · {exits.unique_in_window.toLocaleString()} new in {days} day{days === 1 ? '' : 's'}</span>
            </span>
          }
        />
        {pool.unchecked > 0 && (
          <KeyValue label="Not checked yet" value={<span className="tabular-nums" title="Proxies no health check has seen the exit of yet">{pool.unchecked.toLocaleString()}</span>} />
        )}
        {pool.duplicated > 0 && (
          <KeyValue label="Duplicate IPs" value={<span className="tabular-nums text-warning" title="Exit IPs more than one proxy holds at once">{pool.duplicated.toLocaleString()}</span>} />
        )}
      </>
    )
  }
  const tag = coverage ? coverageLabel(exits.coverage) : null
  return (
    <>
      <KeyValue
        label="Unique exit IPs"
        value={
          <span className="tabular-nums" title={tag?.title}>
            {exits.unique_in_window.toLocaleString()}
            <span className="text-fg-subtle font-normal"> / {exits.unique_total.toLocaleString()} ever</span>
            {tag && <span className="ml-1.5 text-[10px] uppercase tracking-wide text-warning">{tag.text}</span>}
          </span>
        }
      />
      {exits.unique_total > 0 && <KeyValue label="Reused IPs" value={`${Math.round((exits.reused / exits.unique_total) * 1000) / 10}%`} />}
    </>
  )
}

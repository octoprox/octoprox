// Copyright 2026 Octoprox Authors
// SPDX-License-Identifier: Apache-2.0

import { useState } from 'react'
import type { McpAccess } from '../api/client'
import { MCP_CLIENTS, mcpAddress, type McpClientId } from '../utils/mcpClients'
import { CopyButton, Tabs } from './ui'

const CLIENT_KEY = 'octoprox_mcp_client'
const MASK = '********'
// The copy buttons are a whole fingertip on touch.
const TOUCH_COPY = 'pointer-coarse:min-h-11 pointer-coarse:min-w-11 inline-flex items-center justify-center'

/** The viewer's last client, or the first. */
function savedClient(): McpClientId {
  try {
    const saved = localStorage.getItem(CLIENT_KEY)
    const client = MCP_CLIENTS.find((c) => c.id === saved)
    if (client) return client.id
  } catch { /* storage unavailable */ }
  return MCP_CLIENTS[0].id
}

/** The address assistants connect to, with a copy button, and that apps which sign in need nothing else. */
export function McpAddress({ mcp }: { mcp: McpAccess }) {
  const address = mcpAddress(mcp.url, window.location.origin)
  return (
    <div className="@container rounded-lg border border-line">
      <div className="flex items-center gap-2 px-3 py-2">
        {/* In a narrow row the label sits above, so the address keeps the width. */}
        <div className="flex-1 min-w-0 @sm:flex @sm:items-center @sm:gap-2">
          <div className="@sm:flex-none text-xs text-fg-muted">AI assistants</div>
          <div className="@sm:flex-1 min-w-0 font-mono text-[12.5px] text-fg break-all">{address}</div>
        </div>
        <CopyButton text={address} label="Copy address" className={TOUCH_COPY} />
      </div>
      {mcp.app_sign_in && (
        <p className="px-3 py-2 border-t border-line text-xs text-fg-muted">
          claude.ai and ChatGPT connect with just this address: add it as a custom connector there and sign in.
        </p>
      )}
    </div>
  )
}

/**
 * Ready-made setup for each AI assistant with a token just made for them. The token is masked on screen and real in
 * what is copied, as on the Connect page.
 */
export function AssistantSetup({ mcp, token, prefix }: { mcp: McpAccess; token: string; prefix: string }) {
  const [clientId, setClientId] = useState<McpClientId>(savedClient)
  const choose = (next: McpClientId) => {
    setClientId(next)
    try { localStorage.setItem(CLIENT_KEY, next) } catch { /* storage unavailable */ }
  }
  const client = MCP_CLIENTS.find((c) => c.id === clientId) ?? MCP_CLIENTS[0]
  const address = mcpAddress(mcp.url, window.location.origin)
  const asksForToken = client.id === 'vscode'
  return (
    <div className="space-y-3">
      <McpAddress mcp={mcp} />
      <div className="rounded-lg border border-line overflow-hidden">
        <Tabs<McpClientId> tabs={MCP_CLIENTS} active={client.id} onChange={choose} size="sm" sideways className="px-2 pointer-coarse:*:min-h-11" />
        <div className="p-3 space-y-2">
          <p className="text-xs text-fg-muted">{client.where}</p>
          <div className="relative">
            <pre className="text-[12px] leading-relaxed font-mono bg-surface-raised rounded-lg p-3 pr-10 pointer-coarse:pr-12 pointer-coarse:min-h-14 overflow-x-auto whitespace-pre">{client.snippet(address, `${prefix}${MASK}`)}</pre>
            <div className="absolute top-1.5 right-1.5 rounded-sm bg-surface-raised">
              <CopyButton text={client.snippet(address, token)} label={`Copy ${client.label} setup`} className={TOUCH_COPY} />
            </div>
          </div>
          <p className="text-xs text-fg-subtle">
            {asksForToken ? 'Paste the token above when VS Code asks for it.' : 'The token is hidden here; the copied setup includes it.'}
          </p>
        </div>
      </div>
    </div>
  )
}

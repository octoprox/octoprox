// Copyright 2026 Octoprox Authors
// SPDX-License-Identifier: Apache-2.0

import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Bot, Check, Copy, KeyRound, Plus, Trash2, Unlink } from 'lucide-react'
import {
  ApiTokenCreated, ApiTokenSummary, AuthIdentity, McpAccess,
  createApiToken, deleteApiToken, deleteAuthIdentity, fetchApiTokens, fetchAuthIdentities,
} from '../api/client'
import { useToast } from '../contexts/ToastContext'
import { formatDate, formatDateTime, relativeTime } from '../utils/format'
import { Alert, Badge, Button, ConfirmDialog, Input, Label, LogoLoader, QueryContent, Modal, ModalHeader, Select } from './ui'
import { ProviderMark } from './SignInProviderMark'
import { AssistantSetup, McpAddress } from './AssistantSetup'

/**
 * The two "how do I get in" panels, shared by the Account page (a person's
 * own) and the user inspector (an admin looking at someone else's). With a
 * userId they talk to the admin endpoints; without one, to /me.
 */

const EXPIRY_OPTIONS: { value: string; label: string }[] = [
  { value: '30', label: '30 days' },
  { value: '90', label: '90 days' },
  { value: '365', label: '1 year' },
  { value: '', label: 'Never' },
]

// What a new token is for: each choice with what it does, a whole line to tap on touch.
const PURPOSE_OPTIONS: { mcpOnly: boolean; label: string; description: string }[] = [
  { mcpOnly: false, label: 'Scripts (API)', description: 'works with the REST API, not with AI assistants' },
  { mcpOnly: true, label: 'AI assistant (MCP)', description: 'works only for AI assistants; the API refuses it' },
]
// A new token for an AI assistant starts at 90 days.
const MCP_EXPIRY = '90'

export function ApiTokensPanel({ userId, canCreate = true, compact = false, serviceAccount = false }: { userId?: string; canCreate?: boolean; compact?: boolean; serviceAccount?: boolean }) {
  const queryClient = useQueryClient()
  const toast = useToast()
  const queryKey = ['api-tokens', userId ?? 'me']
  const tokensQuery = useQuery({ queryKey, queryFn: () => fetchApiTokens(userId) })
  const tokens = tokensQuery.data?.tokens ?? []
  // AI assistants' address and setup show only while /mcp is on; tokens made for them stay listed and revocable.
  // A service account signs in nowhere, so no app connects as it.
  const access = tokensQuery.data?.mcp
  const mcp = access?.enabled ? (serviceAccount ? { ...access, app_sign_in: false } : access) : null
  const [creating, setCreating] = useState(false)
  const [created, setCreated] = useState<ApiTokenCreated | null>(null)
  const [pendingRevoke, setPendingRevoke] = useState<ApiTokenSummary | null>(null)

  const changed = () => {
    queryClient.invalidateQueries({ queryKey })
    // The user list counts each user's tokens.
    if (userId) queryClient.invalidateQueries({ queryKey: ['users'] })
  }
  const revoke = useMutation({
    mutationFn: (token: ApiTokenSummary) => deleteApiToken(token.id, userId),
    onSuccess: (_, token) => { changed(); setPendingRevoke(null); toast.show(token.connected_app ? 'App disconnected' : 'Token revoked') },
    onError: (e: Error, token) => {
      setPendingRevoke(null)
      toast.show(e.message || (token.connected_app ? 'Failed to disconnect the app' : 'Failed to revoke token'), 'error')
    },
  })

  return (
    <div>
      <div className="flex items-center justify-between gap-3 mb-2">
        <div className="text-[11px] font-semibold uppercase tracking-wider text-fg-subtle">API tokens</div>
        {canCreate && (
          <Button type="button" size="sm" variant="outline" onClick={() => setCreating(true)} className="pointer-coarse:h-11">
            <Plus className="w-3.5 h-3.5" /> New token
          </Button>
        )}
      </div>
      {!compact && (
        <p className="text-xs text-fg-muted mb-3">
          A token authenticates scripts and API clients as this user, with the user's current role, until it is revoked. Send it as <span className="font-mono">Authorization: Bearer octo_…</span>.
          {mcp && ' A token for an AI assistant works only for AI assistants.'}
          {mcp?.app_sign_in && ' Apps that sign in as this user are listed here too.'}
        </p>
      )}
      {mcp && !compact && <div className="mb-3"><McpAddress mcp={mcp} /></div>}
      <QueryContent query={tokensQuery} what="the tokens" loader={<LogoLoader size="sm" className="py-4" />}>
        {tokens.length === 0 ? (
          <div className="text-xs text-fg-muted">No tokens.</div>
        ) : (
          <ul className="divide-y divide-line rounded-lg border border-line">
            {tokens.map((t) => (
              <li key={t.id} className="flex items-center gap-3 px-3 py-2">
                {t.connected_app ? <Bot className="w-4 h-4 text-fg-subtle flex-none" /> : <KeyRound className="w-4 h-4 text-fg-subtle flex-none" />}
                <div className="flex-1 min-w-0">
                  {/* Wraps on a narrow screen, so the name keeps its line beside the badges. */}
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-sm min-w-0">
                    <span className="font-medium truncate max-w-full">{t.name}</span>
                    {/* An app is told by the host that vouches for its name; a token by its first characters. */}
                    {t.connected_app
                      ? t.connected_app.host
                        ? <span className="text-[11px] text-fg-subtle truncate max-w-full">{t.connected_app.host}</span>
                        : <span className="text-[11px] italic text-fg-subtle flex-none">unverified</span>
                      : <span className="font-mono text-[11px] text-fg-subtle flex-none">{t.token_prefix}…</span>}
                    {t.mcp_only && <Badge color="blue" className="flex-none">MCP</Badge>}
                    {t.expired && <Badge color="red" className="flex-none">expired</Badge>}
                  </div>
                  <div className="text-[11px] text-fg-muted">
                    {t.last_used_at ? `Last used ${relativeTime(t.last_used_at)}` : 'Never used'}
                    {' · '}{t.connected_app && t.expires_at ? `connected until ${formatDate(t.expires_at)}` : t.expires_at ? `expires ${formatDate(t.expires_at)}` : 'no expiry'}
                    {t.created_by && userId ? ` · issued by ${t.created_by}` : ''}
                  </div>
                </div>
                <Button type="button" size="sm" variant="danger-ghost" onClick={() => setPendingRevoke(t)} title={t.connected_app ? 'Disconnect' : 'Revoke'} aria-label={t.connected_app ? `Disconnect ${t.name}` : `Revoke ${t.name}`} className="pointer-coarse:h-11 pointer-coarse:min-w-11">
                  <Trash2 className="w-3.5 h-3.5" />
                </Button>
              </li>
            ))}
          </ul>
        )}
      </QueryContent>

      {creating && (
        <CreateTokenDialog
          userId={userId}
          mcpEnabled={mcp !== null}
          onClose={() => setCreating(false)}
          onCreated={(result) => { setCreating(false); setCreated(result); changed() }}
        />
      )}
      {created && <ShowTokenDialog result={created} mcp={mcp} onClose={() => setCreated(null)} />}
      {pendingRevoke && (
        <ConfirmDialog
          title={`${pendingRevoke.connected_app ? 'Disconnect' : 'Revoke'} "${pendingRevoke.name}"?`}
          message={pendingRevoke.connected_app
            ? 'The app loses access at once. To use it again, connect it again from the app.'
            : 'Anything still using this token gets 401 on its next call. This cannot be undone; issue a new token instead.'}
          confirmLabel={pendingRevoke.connected_app ? 'Disconnect' : 'Revoke'}
          onCancel={() => setPendingRevoke(null)}
          onConfirm={() => revoke.mutate(pendingRevoke)}
          isLoading={revoke.isPending}
        />
      )}
    </div>
  )
}

function CreateTokenDialog({ userId, mcpEnabled, onClose, onCreated }: { userId?: string; mcpEnabled: boolean; onClose: () => void; onCreated: (r: ApiTokenCreated) => void }) {
  const [name, setName] = useState('')
  const [expiry, setExpiry] = useState('90')
  const [mcpOnly, setMcpOnly] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const create = useMutation({
    mutationFn: () => createApiToken({ name: name.trim(), expires_in_days: expiry ? Number(expiry) : null, mcp_only: mcpOnly }, userId),
    onSuccess: onCreated,
    onError: (e: Error) => setError(e.message || 'Failed to create token'),
  })
  const choosePurpose = (next: boolean) => {
    setMcpOnly(next)
    if (next) setExpiry(MCP_EXPIRY)
  }
  return (
    <Modal onClose={onClose}>
      <form className="p-4 sm:p-6" onSubmit={(e) => { e.preventDefault(); if (name.trim()) create.mutate() }}>
        <ModalHeader title="New API token" onClose={onClose} />
        {error && <Alert variant="error" className="mb-4">{error}</Alert>}
        <div className="space-y-4">
          {mcpEnabled && (
            <fieldset>
              <legend className="text-sm font-medium text-fg-muted mb-1">For</legend>
              <div className="space-y-1">
                {PURPOSE_OPTIONS.map((option) => (
                  <label key={option.label} className="flex items-start gap-2 py-0.5 text-xs leading-relaxed text-fg-muted cursor-pointer pointer-coarse:min-h-11 pointer-coarse:items-center">
                    <input
                      type="radio" name="token-purpose" className="w-4 h-4 mt-0.5 flex-none pointer-coarse:mt-0"
                      checked={mcpOnly === option.mcpOnly} onChange={() => choosePurpose(option.mcpOnly)}
                    />
                    <span><span className="font-medium text-fg">{option.label}</span>: {option.description}.</span>
                  </label>
                ))}
              </div>
            </fieldset>
          )}
          <div>
            <Label htmlFor="token-name">Name</Label>
            <Input id="token-name" value={name} onChange={(e) => setName(e.target.value)} placeholder={mcpOnly ? 'What will use it, e.g. Claude Code on my laptop' : 'What will use it, e.g. CI pipeline'} autoFocus required maxLength={100} />
          </div>
          <div>
            <Label htmlFor="token-expiry">Expires</Label>
            <Select id="token-expiry" value={expiry} onChange={(e) => setExpiry(e.target.value)}>
              {EXPIRY_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
            </Select>
          </div>
        </div>
        <div className="flex justify-end gap-2 mt-6">
          <Button type="button" variant="outline" size="sm" onClick={onClose} className="pointer-coarse:h-11">Cancel</Button>
          <Button type="submit" size="sm" disabled={!name.trim() || create.isPending} className="pointer-coarse:h-11">{create.isPending ? 'Creating…' : 'Create token'}</Button>
        </div>
      </form>
    </Modal>
  )
}

function ShowTokenDialog({ result, mcp, onClose }: { result: ApiTokenCreated; mcp: McpAccess | null; onClose: () => void }) {
  const [copied, setCopied] = useState(false)
  const copy = async () => {
    try { await navigator.clipboard.writeText(result.token) } catch { /* shown below regardless */ }
    setCopied(true)
    setTimeout(() => setCopied(false), 2000)
  }
  const setup = result.api_token.mcp_only && mcp !== null
  return (
    <Modal onClose={onClose} className={setup ? 'max-w-lg max-h-[90dvh] overflow-y-auto overscroll-contain' : undefined}>
      <div className="p-4 sm:p-6">
        <ModalHeader title={`Token "${result.api_token.name}"`} onClose={onClose} />
        <Alert variant="warning" className="text-sm mb-4">Copy it now. The token is shown once and cannot be fetched again; only a hash is kept.</Alert>
        <div className="flex items-stretch gap-2">
          <code className="flex-1 min-w-0 font-mono text-xs bg-surface-raised rounded-lg p-3 break-all select-all">{result.token}</code>
          <Button type="button" variant="outline" size="sm" onClick={copy} className="flex-none pointer-coarse:h-11">
            {copied ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />} {copied ? 'Copied' : 'Copy'}
          </Button>
        </div>
        {setup && (
          <div className="mt-5">
            <h3 className="text-sm font-semibold text-fg mb-2">Set up your assistant</h3>
            <AssistantSetup mcp={mcp} token={result.token} prefix={result.api_token.token_prefix} />
          </div>
        )}
        <div className="flex justify-end mt-6">
          <Button type="button" size="sm" onClick={onClose} className="pointer-coarse:h-11">Done</Button>
        </div>
      </div>
    </Modal>
  )
}

export function LinkedSignInsPanel({ userId, compact = false }: { userId?: string; compact?: boolean }) {
  const queryClient = useQueryClient()
  const toast = useToast()
  const queryKey = ['auth-identities', userId ?? 'me']
  const identitiesQuery = useQuery({ queryKey, queryFn: () => fetchAuthIdentities(userId) })
  const { data: identities = [] } = identitiesQuery
  const [pendingUnlink, setPendingUnlink] = useState<AuthIdentity | null>(null)

  const unlink = useMutation({
    mutationFn: (id: string) => deleteAuthIdentity(id, userId),
    onSuccess: () => { queryClient.invalidateQueries({ queryKey }); setPendingUnlink(null); toast.show('Sign-in unlinked') },
    onError: (e: Error) => { setPendingUnlink(null); toast.show(e.message || 'Failed to unlink', 'error') },
  })

  return (
    <div>
      <div className="text-[11px] font-semibold uppercase tracking-wider text-fg-subtle mb-2">Linked sign-ins</div>
      {!compact && (
        <p className="text-xs text-fg-muted mb-3">
          Provider accounts this user has signed in with. A provider links itself the first time its verified email matches the user's email; nothing to set up here.
        </p>
      )}
      <QueryContent query={identitiesQuery} what="the linked sign-ins" loader={<LogoLoader size="sm" className="py-4" />}>
        {identities.length === 0 ? (
          <div className="text-xs text-fg-muted">None yet.</div>
        ) : (
          <ul className="divide-y divide-line rounded-lg border border-line">
            {identities.map((i) => (
              <li key={i.id} className="flex items-center gap-3 px-3 py-2">
                <ProviderMark kind={i.provider} className="w-4 h-4 text-fg-subtle flex-none" />
                <div className="flex-1 min-w-0">
                  <div className="text-sm"><span className="font-medium">{i.label}</span> <span className="text-fg-muted">{i.email}</span></div>
                  <div className="text-[11px] text-fg-muted">
                    Linked {formatDateTime(i.created_at)}{i.last_login_at ? ` · last sign-in ${relativeTime(i.last_login_at)}` : ''}
                  </div>
                </div>
                <Button type="button" size="sm" variant="danger-ghost" onClick={() => setPendingUnlink(i)} title="Unlink">
                  <Unlink className="w-3.5 h-3.5" />
                </Button>
              </li>
            ))}
          </ul>
        )}
      </QueryContent>
      {pendingUnlink && (
        <ConfirmDialog
          title={`Unlink ${pendingUnlink.label}?`}
          message="Signing in with this provider again relinks it as long as the verified email still matches. Unlinking does not end sessions already open."
          confirmLabel="Unlink"
          onCancel={() => setPendingUnlink(null)}
          onConfirm={() => unlink.mutate(pendingUnlink.id)}
          isLoading={unlink.isPending}
        />
      )}
    </div>
  )
}

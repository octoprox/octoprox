// Copyright 2026 Octoprox Authors
// SPDX-License-Identifier: Apache-2.0

import { useState, type ReactNode } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useSearchParams } from 'react-router'
import { AlertCircle, CornerDownLeft, History, KeyRound, Timer } from 'lucide-react'
import octoproxLogo from '../assets/logos/octoprox_horizontal.svg'
import octoproxLogoDark from '../assets/logos/octoprox_horizontal_dark.svg'
import { useAuth } from '../contexts/AuthContext'
import { useTheme } from '../contexts/ThemeContext'
import { useDocumentTitle } from '../hooks/useUrlState'
import { decideOAuthRequest, fetchOAuthRequest, isRefused, type OAuthRequest, type OAuthTool } from '../api/client'
import { Alert, Badge, Button, LogoLoader } from './ui'
import { LoadError } from './ui/LoadError'

// As much of an error's description as the server hands the page; a longer one did not come from it.
const DESCRIPTION_CHARS = 200

/**
 * Where a person answers an AI app's sign-in: what the app is, who it would act as and what that lets it do, then
 * Approve or Deny, which send the browser back to the app. Inside a frame it shows nothing to click, so no other
 * site can dress up its Approve button.
 */
export default function OAuthConsent({ onLogout }: { onLogout: () => void }) {
  const [params] = useSearchParams()
  useDocumentTitle('Connect an app')
  const requestId = params.get('request')
  const problem = consentProblem(params)
  return <ConsentShell>{problem ?? (requestId && <Consent requestId={requestId} onLogout={onLogout} />)}</ConsentShell>
}

/** The consent page before anyone signs in: why the sign-in cannot go on, else `signedIn`, which signs a person in first. */
export function ConsentGate({ signedIn }: { signedIn: ReactNode }) {
  const [params] = useSearchParams()
  useDocumentTitle('Connect an app')
  const problem = consentProblem(params)
  return problem ? <ConsentShell>{problem}</ConsentShell> : <>{signedIn}</>
}

/** A refusal inside a frame, or why the app's sign-in could not start; null when there is a request to answer. */
function consentProblem(params: URLSearchParams): ReactNode {
  if (window.top !== window.self) {
    return <Refusal title="This page cannot open here">Open the sign-in in its own browser tab.</Refusal>
  }
  if (params.get('error') !== null || !params.get('request')) {
    return (
      <Refusal title="This sign-in could not start">
        {(params.get('error_description') || 'The app asked for something this install cannot do.').slice(0, DESCRIPTION_CHARS)}
      </Refusal>
    )
  }
  return null
}

/** The full-screen card the sign-in pages share, with its own side gutter on phones. */
function ConsentShell({ children }: { children: ReactNode }) {
  const { isDark } = useTheme()
  return (
    <div className="min-h-dvh flex items-center justify-center bg-bg px-4 py-6">
      <div className="w-full max-w-md bg-surface rounded-lg shadow-lg p-5 sm:p-8">
        <div className="text-center mb-6">
          <img src={isDark ? octoproxLogoDark : octoproxLogo} alt="Octoprox" className="h-10 sm:h-12 mx-auto" />
        </div>
        {children}
      </div>
    </div>
  )
}

/** Why there is nothing to answer, and, unless the reason says so itself, to start again: no buttons. */
function Refusal({ title, children, again = true }: { title: string; children: ReactNode; again?: boolean }) {
  return (
    <div className="space-y-4">
      <h1 className="text-lg font-semibold text-fg text-center">{title}</h1>
      <Alert variant="error" role="alert" className="flex items-start gap-3">
        <AlertCircle className="w-5 h-5 shrink-0" />
        <p className="text-sm min-w-0 wrap-break-word">{children}</p>
      </Alert>
      {again && <p className="text-sm text-fg-muted text-center">Start the sign-in again from the app.</p>}
    </div>
  )
}

function Consent({ requestId, onLogout }: { requestId: string; onLogout: () => void }) {
  // Per person: someone else signing in after Sign out sees the sign-in as it is for them.
  const { authStatus } = useAuth()
  const query = useQuery({
    queryKey: ['oauth-request', requestId, authStatus?.user_id],
    queryFn: () => fetchOAuthRequest(requestId),
    // Answered once: asking again after the answer finds it gone.
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    retry: (count, error) => !isRefused(error) && count < 2,
  })
  // The answer is sent; the page stays for an app's own scheme, which the browser hands to the app.
  const [sent, setSent] = useState(false)
  const decide = useMutation({
    mutationFn: (approve: boolean) => decideOAuthRequest(requestId, approve),
    onSuccess: (redirectUrl) => {
      setSent(true)
      window.location.replace(redirectUrl)
    },
  })

  if (query.data === undefined) {
    if (query.error && isRefused(query.error)) return <Refusal title="Nothing to answer" again={false}>{query.error.message}</Refusal>
    if (query.error) return <LoadError what="this sign-in" query={query} />
    return <LogoLoader className="py-8" />
  }
  if (sent) {
    return (
      <div className="space-y-2 text-center">
        <h1 className="text-lg font-semibold text-fg">{decide.variables ? 'Approved' : 'Denied'}</h1>
        <p className="text-sm text-fg-muted">Taking you back to the app. You can close this page if it stays open.</p>
      </div>
    )
  }

  const view = query.data
  const gone = decide.isError && isRefused(decide.error)
  return (
    <div className="space-y-5">
      <AppHeader view={view} />
      <p className="text-sm text-fg-muted text-center wrap-break-word">
        Signed in as <span className="font-medium text-fg">{view.username}</span> ({view.role}).{' '}
        <button type="button" onClick={onLogout} className="text-primary hover:underline pointer-coarse:min-h-11">Not you? Sign out</button>
      </p>
      <ToolGroups tools={view.tools} />
      <ul className="space-y-2 text-xs leading-relaxed text-fg-muted">
        <Fact icon={<KeyRound />}>It never sees passwords, tokens or vendor credentials.</Fact>
        <Fact icon={<Timer />}>
          It stays connected while you use it and disconnects after {view.connected_days} days without use. You can disconnect it any time under Account, API tokens.
        </Fact>
        {view.tools.some((t) => t.changes) && <Fact icon={<History />}>Its changes show in History, marked as made through an AI assistant.</Fact>}
        <Fact icon={<CornerDownLeft />}>
          Either way, you go back to <span className="font-mono text-fg break-all">{view.redirect_to}</span>.
        </Fact>
      </ul>
      {decide.isError && <Alert variant="error" role="alert" className="wrap-break-word">{decide.error.message}</Alert>}
      {!gone && (
        <div className="flex gap-2">
          <Button type="button" variant="outline" className="flex-1 pointer-coarse:h-11" disabled={decide.isPending} onClick={() => decide.mutate(false)}>Deny</Button>
          <Button type="button" className="flex-1 pointer-coarse:h-11" disabled={decide.isPending} onClick={() => decide.mutate(true)}>Approve</Button>
        </div>
      )}
    </div>
  )
}

/** The app and who vouches for its name; one that registered itself is marked unverified. */
function AppHeader({ view }: { view: OAuthRequest }) {
  return (
    <div className="text-center space-y-2">
      <h1 className="text-lg font-semibold text-fg wrap-break-word">{view.app} wants to use Octoprox as you</h1>
      {view.host ? (
        <p className="text-sm text-fg-muted wrap-break-word">Its name is vouched for by <span className="font-medium text-fg">{view.host}</span>.</p>
      ) : (
        <Alert variant="warning" className="text-left text-xs leading-relaxed">
          <Badge color="yellow" className="mr-1.5">Unverified</Badge>
          This app named itself, so nobody vouches for who made it. Approve only if you started this from an app you trust.
        </Alert>
      )}
    </div>
  )
}

/** The tools the person's role lets the app call, what it can read apart from what it can change. */
function ToolGroups({ tools }: { tools: OAuthTool[] }) {
  const groups = [
    { title: 'Reads', tools: tools.filter((t) => !t.changes) },
    { title: 'Changes', tools: tools.filter((t) => t.changes) },
  ].filter((group) => group.tools.length > 0)
  return (
    <div className="rounded-lg border border-line p-3 space-y-3">
      <p className="text-xs text-fg-muted">With your role it could:</p>
      <div className="grid grid-cols-1 min-[420px]:grid-cols-2 gap-3">
        {groups.map((group) => (
          <div key={group.title}>
            <div className="text-[11px] font-semibold uppercase tracking-wider text-fg-subtle mb-1">{group.title}</div>
            <ul className="space-y-0.5 text-[13px] text-fg">
              {group.tools.map((tool) => <li key={tool.name}>{tool.title}</li>)}
            </ul>
          </div>
        ))}
      </div>
    </div>
  )
}

function Fact({ icon, children }: { icon: ReactNode; children: ReactNode }) {
  return (
    <li className="flex gap-2 [&>svg]:w-4 [&>svg]:h-4 [&>svg]:flex-none [&>svg]:mt-0.5 [&>svg]:text-fg-subtle">
      {icon}
      <span className="min-w-0">{children}</span>
    </li>
  )
}

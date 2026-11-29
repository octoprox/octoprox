// Copyright 2026 Octoprox Authors
// SPDX-License-Identifier: Apache-2.0

/**
 * How each AI assistant is set up to reach this install's /mcp with a token made for AI assistants: one entry per
 * client, in that client's own config syntax. Pure, so the setup block only renders them.
 */

// Claude Desktop reaches a remote server through this bridge; pinned exactly, as its releases come from a new maintainer.
const MCP_REMOTE = 'mcp-remote@0.17.2'
const SERVER_NAME = 'octoprox'

// Double quotes work in bash, zsh, PowerShell and cmd, and stop zsh globbing an IPv6 [host]. Commands stay on one
// line, as a backslash continues a line only in bash and zsh.
const dq = (s: string) => `"${s.replace(/(["\\$`])/g, '\\$1')}"`
const json = (value: unknown) => JSON.stringify(value, null, 2)
// A JSON string is a valid TOML basic string for these values (no control characters).
const toml = (s: string) => JSON.stringify(s)
const bearer = (token: string) => `Bearer ${token}`

export type McpClientId = 'claude-code' | 'cursor' | 'vscode' | 'codex' | 'gemini' | 'claude-desktop'

export interface McpClient {
  id: McpClientId
  label: string
  /** Where the snippet goes, in a sentence. */
  where: string
  /** The setup for /mcp at `url` with `token`; VS Code's leaves the token out and asks for it. */
  snippet: (url: string, token: string) => string
}

export const MCP_CLIENTS: McpClient[] = [
  {
    id: 'claude-code',
    label: 'Claude Code',
    where: 'Run this in a terminal. --scope user adds it for every project.',
    snippet: (url, token) =>
      `claude mcp add --transport http ${SERVER_NAME} ${dq(url)} --header ${dq(`Authorization: ${bearer(token)}`)} --scope user`,
  },
  {
    id: 'cursor',
    label: 'Cursor',
    where: 'Add this to ~/.cursor/mcp.json, or to .cursor/mcp.json in one project.',
    snippet: (url, token) => json({ mcpServers: { [SERVER_NAME]: { url, headers: { Authorization: bearer(token) } } } }),
  },
  {
    id: 'vscode',
    label: 'VS Code',
    where: 'Run MCP: Open User Configuration and add this. VS Code asks for the token once and keeps it.',
    snippet: (url) => json({
      inputs: [{ type: 'promptString', id: 'octoprox-token', description: 'Octoprox token for AI assistants', password: true }],
      servers: { [SERVER_NAME]: { type: 'http', url, headers: { Authorization: 'Bearer ${input:octoprox-token}' } } },
    }),
  },
  {
    id: 'codex',
    label: 'Codex CLI',
    where: 'Add this to ~/.codex/config.toml.',
    snippet: (url, token) =>
      `[mcp_servers.${SERVER_NAME}]\nurl = ${toml(url)}\nhttp_headers = { "Authorization" = ${toml(bearer(token))} }`,
  },
  {
    id: 'gemini',
    label: 'Gemini CLI',
    where: 'Add this to ~/.gemini/settings.json.',
    snippet: (url, token) => json({ mcpServers: { [SERVER_NAME]: { httpUrl: url, headers: { Authorization: bearer(token) } } } }),
  },
  {
    id: 'claude-desktop',
    label: 'Claude Desktop',
    where: 'In Settings, Developer, Edit Config, add this and restart Claude. It needs Node.js.',
    // No space inside an argument: some clients split arguments at spaces, so the header takes its value from env.
    // mcp-remote refuses a plain-http address other than localhost unless --allow-http is passed.
    snippet: (url, token) => json({
      mcpServers: {
        [SERVER_NAME]: {
          command: 'npx',
          args: ['-y', MCP_REMOTE, url, '--header', 'Authorization:${OCTOPROX_AUTH}', ...(url.startsWith('http://') ? ['--allow-http'] : [])],
          env: { OCTOPROX_AUTH: bearer(token) },
        },
      },
    }),
  },
]

/** Where assistants reach /mcp: the install's public address, or the one this page was opened at. */
export const mcpAddress = (url: string | null, origin: string) => url ?? `${origin}/mcp`

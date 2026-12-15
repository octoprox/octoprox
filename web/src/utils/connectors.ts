// Copyright 2026 Octoprox Authors
// SPDX-License-Identifier: Apache-2.0

import type { Connector, ProviderField, ProviderSummary } from '../api/client'

/** The number of proxies a connector aims for, or null when it has no target (static, vendor lists). */
export const targetTotal = (c: Connector): number | null => c.target?.total ?? null

/** Dynamic sessions: the connector holds one gateway proxy and mints a vendor session per request. */
export const isDynamic = (c: Connector): boolean => c.target?.dynamic === true

type ProxyTypeSummary = ProviderSummary['proxy_types'][number]

/**
 * The proxy type a connector of this provider uses, read as the API reads it: from the credential or the connector
 * config, else its field's default. Undefined for a provider that is no descriptor or a value no type has; null while
 * it is read from a credential not loaded yet.
 */
export function selectedProxyType(
  provider: ProviderSummary | undefined,
  credentialConfig: Record<string, unknown> | undefined,
  connectorConfig: Record<string, unknown>,
): ProxyTypeSummary | undefined | null {
  if (provider?.kind !== 'descriptor') return undefined
  const field = provider.proxy_type_field
  if (!field) return provider.proxy_types[0]
  const [scope, key] = field.split('.', 2)
  const credentialScoped = scope === 'credential'
  if (credentialScoped && credentialConfig === undefined) return null
  const source = (credentialScoped ? credentialConfig : connectorConfig) ?? {}
  let value = source[key]
  if (value == null || value === '') {
    const fields = credentialScoped ? provider.credential_fields : provider.connector_fields
    value = fields.find((f) => f.key === key)?.default
  }
  if (value == null) return undefined
  return provider.proxy_types.find((t) => t.key === String(value))
}

/**
 * Whether a connector of this proxy type can turn HTTP/3 (UDP) on, by the rule the API refuses on: a type of sessions
 * whose provider's YAML declares a UDP relay (`udp`). Null while the type is not known yet.
 */
export const takesUdp = (proxyType: ProxyTypeSummary | undefined | null): boolean | null =>
  proxyType === null ? null : proxyType?.mode === 'session' && proxyType.udp != null

/** A UDP port a provider's YAML gives as a number, or the `|or:` default of a port template; null when it has none. */
export const udpPortDefault = (port: number | string): number | null => {
  if (typeof port === 'number') return port
  const fallback = /\|or:(\d+)\}$/.exec(port.trim())
  return fallback ? Number(fallback[1]) : null
}

/**
 * The UDP port a connector's form gives for a provider's port: the number, or for `{connector.<key>|or:<n>}` the form's
 * value of the key, else that field's default, else n (n alone while `shown` says the field is hidden, as it is not
 * saved then). Null for any other template.
 */
export function udpPortOfConnector(
  port: number | string,
  config: Record<string, string>,
  fields: ProviderField[],
  shown: (field: ProviderField) => boolean,
): string | null {
  if (typeof port === 'number') return String(port)
  const template = /^\{connector\.([A-Za-z_][A-Za-z0-9_]*)(?:\|or:(\d+))?\}$/.exec(port.trim())
  if (!template) return null
  const [, key, fallback] = template
  const field = fields.find((f) => f.key === key)
  if (!field || shown(field)) {
    const given = config[key]?.trim()
    if (given) return given
    if (field?.default != null && field.default !== '') return String(field.default)
  }
  return fallback ?? null
}

/**
 * One line explaining the target, for a hover title. Provider connectors count
 * per country, so "8" is really "1 per country across 8 countries".
 */
export function describeTarget(c: Connector): string | undefined {
  const t = c.target
  if (!t || t.total == null) return undefined
  if (t.dynamic) {
    const scope = t.countries.length > 0 ? `countries: ${t.countries.join(', ')}` : 'any country'
    return `Dynamic sessions · one gateway proxy, a vendor session per request · ${scope}`
  }
  if (t.per_country == null || t.countries.length === 0) return `${t.total} configured`
  // total is per_country times the number of groups; an "all countries" pool also has an ungeo-targeted group.
  const groups = Math.round(t.total / t.per_country)
  const parts = [`${t.per_country} per country`, `${groups} ${groups === 1 ? 'group' : 'groups'}`]
  if (t.on_demand.length > 0) parts.push(`${t.on_demand.length} on demand: ${t.on_demand.join(', ')}`)
  else parts.push(t.countries.join(', '))
  return parts.join(' · ')
}

/** A connector failing to provision or sync: a vendor sync's error is written on each failed try but counted only once it is given up. */
export const hasError = (c: Connector): boolean => !!c.last_error && c.consecutive_errors > 0

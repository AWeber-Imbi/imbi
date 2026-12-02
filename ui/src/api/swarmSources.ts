import { apiClient } from '@/api/client'
import type { components } from '@/types/api-generated'

// Swarm sources and sourced swarms (ADR 0029, Sources).

export type SourceDirectory = Schemas['SourceDirectory']
export type SourceLocation = Schemas['SourceLocation']
export type SourceTest = Schemas['SourceTest']
export type SwarmSource = Schemas['SwarmSourceResponse']
export type SwarmSourceCreate = Schemas['SourceCreate']
export type SwarmSourceDetail = Schemas['SwarmSourceDetail']
export type SwarmSummary = Schemas['Swarm']
export type SwarmVersion = Schemas['SwarmVersion']
export type SwarmVersionDiff = Schemas['SwarmVersionDiff']
type Schemas = components['schemas']

const sources = (orgSlug: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/swarm-sources`
const swarm = (orgSlug: string, slug: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/swarms/${encodeURIComponent(slug)}`

export const swarmSourceKeys = {
  diff: (orgSlug: string, slug: string, version: number) =>
    ['swarmVersionDiff', orgSlug, slug, version] as const,
  source: (orgSlug: string, slug: string) =>
    ['swarmSource', orgSlug, slug] as const,
  sources: (orgSlug: string) => ['swarmSources', orgSlug] as const,
  swarm: (orgSlug: string, slug: string) => ['swarm', orgSlug, slug] as const,
  versions: (orgSlug: string, slug: string) =>
    ['swarmVersions', orgSlug, slug] as const,
}

export const listSwarmSources = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<SwarmSource[]>(`${sources(orgSlug)}/`, undefined, signal)

export const getSwarmSource = (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<SwarmSourceDetail>(
    `${sources(orgSlug)}/${encodeURIComponent(slug)}`,
    undefined,
    signal,
  )

export const createSwarmSource = (orgSlug: string, body: SwarmSourceCreate) =>
  apiClient.post<SwarmSourceDetail>(`${sources(orgSlug)}/`, body)

export const testSwarmSource = (orgSlug: string, body: SourceLocation) =>
  apiClient.post<SourceTest>(`${sources(orgSlug)}/test`, body)

export const syncSwarmSource = (orgSlug: string, slug: string) =>
  apiClient.post<SwarmSourceDetail>(
    `${sources(orgSlug)}/${encodeURIComponent(slug)}/sync`,
  )

export const deleteSwarmSource = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(`${sources(orgSlug)}/${encodeURIComponent(slug)}`)

export const getSwarm = (orgSlug: string, slug: string, signal?: AbortSignal) =>
  apiClient.get<SwarmSummary>(swarm(orgSlug, slug), undefined, signal)

export const listSwarmVersions = (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<SwarmVersion[]>(
    `${swarm(orgSlug, slug)}/versions`,
    undefined,
    signal,
  )

export const getSwarmVersionDiff = (
  orgSlug: string,
  slug: string,
  version: number,
  signal?: AbortSignal,
) =>
  apiClient.get<SwarmVersionDiff>(
    `${swarm(orgSlug, slug)}/versions/${version}/diff`,
    undefined,
    signal,
  )

export const activateSwarm = (orgSlug: string, slug: string, version: number) =>
  apiClient.post<SwarmSummary>(`${swarm(orgSlug, slug)}/activate`, { version })

export const duplicateSwarm = (
  orgSlug: string,
  slug: string,
  body: { name?: string; slug: string; version?: number },
) => apiClient.post<SwarmSummary>(`${swarm(orgSlug, slug)}/duplicate`, body)

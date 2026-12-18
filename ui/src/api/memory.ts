import { apiClient } from '@/api/client'
import type { components } from '@/types/api-generated'

export type MemoryFile = Schemas['MemoryFileDetail']
export type MemoryFileSummary = Schemas['MemoryFileSummary']
export type MemoryFolder = Schemas['MemoryFolder']
export type MemoryRevision = Schemas['MemoryRevision']
type Schemas = components['schemas']

const base = (orgSlug: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/memory`

const file = (orgSlug: string, path: string) =>
  `${base(orgSlug)}/file?path=${encodeURIComponent(path)}`

export const listMemory = (
  orgSlug: string,
  folder: string,
  signal?: AbortSignal,
) => apiClient.get<MemoryFolder>(`${base(orgSlug)}/`, { folder }, signal)

export const readMemoryFile = (
  orgSlug: string,
  path: string,
  signal?: AbortSignal,
) => apiClient.get<MemoryFile>(file(orgSlug, path), undefined, signal)

/** `version` is the version that was read: null for a new file. */
export const writeMemoryFile = (
  orgSlug: string,
  path: string,
  content: string,
  version: null | number,
) => apiClient.put<MemoryFile>(file(orgSlug, path), { content, version })

export const deleteMemoryFile = (orgSlug: string, path: string) =>
  apiClient.delete<void>(file(orgSlug, path))

export const listMemoryRevisions = (
  orgSlug: string,
  path: string,
  signal?: AbortSignal,
) =>
  apiClient.get<MemoryRevision[]>(
    `${base(orgSlug)}/revisions`,
    { path },
    signal,
  )

/** Undo one edit. Null when the undo deletes the file. */
export const revertMemoryRevision = (
  orgSlug: string,
  path: string,
  version: number,
) =>
  apiClient.post<MemoryFile | null>(`${base(orgSlug)}/revert`, {
    path,
    version,
  })

/** A zip file of the memory files that the caller can read. */
export const exportMemory = (orgSlug: string) =>
  apiClient.getBlob(`${base(orgSlug)}/export`)

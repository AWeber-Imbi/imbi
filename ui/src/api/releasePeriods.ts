import { apiClient, ApiError } from '@/api/client'
import type { PatchOperation } from '@/types'
import type { components } from '@/types/api-generated'

export type PendingReleaseApproval = Schemas['PendingReleaseApproval']

export type ReleaseApproval = Schemas['ReleaseApprovalResponse']
export type ReleaseApprovalItem = Schemas['ReleaseApprovalItem']
export type ReleasePeriod = Schemas['ReleasePeriodResponse']
export type ReleasePeriodCreate = Schemas['ReleasePeriodCreate']
export type ReleasePeriodStatus = Schemas['ReleasePeriodEnvironmentStatus']
type Schemas = components['schemas']

const org = (orgSlug: string) => `/organizations/${encodeURIComponent(orgSlug)}`

export const listReleasePeriods = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<ReleasePeriod[]>(
    `${org(orgSlug)}/release-periods`,
    undefined,
    signal,
  )

export const createReleasePeriod = (
  orgSlug: string,
  body: ReleasePeriodCreate,
) => apiClient.post<ReleasePeriod>(`${org(orgSlug)}/release-periods`, body)

export const patchReleasePeriod = (
  orgSlug: string,
  slug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<ReleasePeriod>(
    `${org(orgSlug)}/release-periods/${encodeURIComponent(slug)}`,
    operations,
  )

export const deleteReleasePeriod = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(
    `${org(orgSlug)}/release-periods/${encodeURIComponent(slug)}`,
  )

export const listPendingApprovals = (
  orgSlug: string,
  includeUpcoming: boolean,
  signal?: AbortSignal,
) =>
  apiClient.get<PendingReleaseApproval[]>(
    `${org(orgSlug)}/release-approvals/pending`,
    { include_upcoming: String(includeUpcoming) },
    signal,
  )

export const listReleaseApprovals = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<ReleaseApproval[]>(
    `${org(orgSlug)}/release-approvals`,
    undefined,
    signal,
  )

export const approveReleases = (
  orgSlug: string,
  items: ReleaseApprovalItem[],
  reason: string,
) =>
  apiClient.post<Schemas['ReleaseApprovalBulkResult'][]>(
    `${org(orgSlug)}/release-approvals/bulk`,
    { items, reason },
  )

export const revokeReleaseApproval = (orgSlug: string, id: string) =>
  apiClient.delete<ReleaseApproval>(
    `${org(orgSlug)}/release-approvals/${encodeURIComponent(id)}`,
  )

export const getReleasePeriodStatus = (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<ReleasePeriodStatus[]>(
    `${org(orgSlug)}/projects/${encodeURIComponent(projectId)}/release-period-status`,
    undefined,
    signal,
  )

/** True when `error` is the deploy gate's release-period refusal. */
export const isReleasePeriodRefusal = (error: unknown): boolean =>
  error instanceof ApiError &&
  error.status === 409 &&
  (error.data as undefined | { detail?: { error?: string } })?.detail?.error ===
    'release_period_blocked'

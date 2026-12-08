import { apiClient } from '@/api/client'
import type { components } from '@/types/api-generated'

export type PullRequestCounts =
  components['schemas']['PullRequestCountsResponse']

/** Open PRs and unshipped merges of the organization, by project and team. */
export const getPullRequestCounts = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<PullRequestCounts>(
    `/organizations/${encodeURIComponent(orgSlug)}/pull-requests/counts`,
    undefined,
    signal,
  )

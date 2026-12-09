import { useQuery } from '@tanstack/react-query'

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

/**
 * Open PRs and unshipped merges of the organization by project and
 * team, drafts and archived projects left out. One cache entry for
 * every page that shows them.
 */
export function usePullRequestCounts(orgSlug: string, enabled = true) {
  return useQuery({
    enabled: !!orgSlug && enabled,
    queryFn: ({ signal }) => getPullRequestCounts(orgSlug, signal),
    queryKey: ['pullRequestCounts', orgSlug],
  })
}

import { useQuery } from '@tanstack/react-query'

import { listOperationsLog } from '@/api/endpoints'
import type { OperationsLogRecord } from '@/types'

// The most pages one query reads to fill the widget.
const MAX_PAGES = 5

export function useRecentDeployments(orgSlug: string, limit = 50) {
  return useQuery({
    enabled: Boolean(orgSlug),
    queryFn: async ({ signal }) => {
      // Legacy release-action rows of services stay ``Deployed`` with no
      // environment. They are not deployments, so the widget skips them
      // and reads more pages to fill the limit.
      const deployments: OperationsLogRecord[] = []
      let cursor: string | undefined
      for (let pages = 0; pages < MAX_PAGES; pages++) {
        const page = await listOperationsLog(
          orgSlug,
          { cursor, filters: { entry_type: 'Deployed' }, limit },
          signal,
        )
        deployments.push(
          ...page.entries.filter((entry) => Boolean(entry.environment_slug)),
        )
        cursor = page.nextCursor
        if (!cursor || deployments.length >= limit) break
      }
      return deployments.slice(0, limit)
    },
    queryKey: ['recentDeployments', orgSlug, limit],
  })
}

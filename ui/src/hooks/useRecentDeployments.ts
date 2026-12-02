import { useQuery } from '@tanstack/react-query'

import { listOperationsLog } from '@/api/endpoints'

export function useRecentDeployments(orgSlug: string, limit = 50) {
  return useQuery({
    enabled: Boolean(orgSlug),
    queryFn: async ({ signal }) => {
      const page = await listOperationsLog(
        orgSlug,
        { filters: { entry_type: 'Deployed' }, limit },
        signal,
      )
      // Legacy release-action rows of services stay ``Deployed`` with no
      // environment. They are not deployments, so the widget skips them.
      return page.entries.filter((entry) => Boolean(entry.environment_slug))
    },
    queryKey: ['recentDeployments', orgSlug, limit],
  })
}

import { useQuery } from '@tanstack/react-query'

import { listOperationsLog } from '@/api/endpoints'

export function useRecentDeployments(orgSlug: string, limit = 50) {
  return useQuery({
    enabled: Boolean(orgSlug),
    queryFn: async ({ signal }) => {
      // Legacy release-action rows of services stay ``Deployed`` with no
      // environment. They are not deployments, so the server drops them
      // before it pages.
      const page = await listOperationsLog(
        orgSlug,
        { filters: { entry_type: 'Deployed', has_environment: true }, limit },
        signal,
      )
      return page.entries
    },
    queryKey: ['recentDeployments', orgSlug, limit],
  })
}

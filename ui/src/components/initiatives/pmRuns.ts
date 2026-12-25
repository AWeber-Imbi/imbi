import { useQuery } from '@tanstack/react-query'

import { listPMRuns } from '@/api/endpoints'
import { queryKeys } from '@/lib/queryKeys'
import type { PMRuns } from '@/types'

/** Whether a run that a person asked for has no answer yet. */
export function isWaiting({ messages }: PMRuns): boolean {
  const answers = messages.filter((m) => m.kind !== 'error')
  const last = answers[answers.length - 1]
  return last?.kind === 'person'
}

/** The conversation with the PM agent. It reads again often while a run
 * waits, because imbi-pm answers on its next poll. */
export function usePMRuns(orgSlug: string, key: string) {
  return useQuery({
    queryFn: ({ signal }) => listPMRuns(orgSlug, key, signal),
    queryKey: queryKeys.initiatives(orgSlug, key, 'pm-runs'),
    refetchInterval: ({ state }) =>
      state.data && isWaiting(state.data) ? 5_000 : 30_000,
  })
}

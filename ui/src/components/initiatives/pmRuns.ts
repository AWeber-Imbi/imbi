import { useQuery } from '@tanstack/react-query'

import { listPMRuns } from '@/api/endpoints'
import { queryKeys } from '@/lib/queryKeys'
import type { PMMessage } from '@/types'

/** How long a run is read often. After this, imbi-pm does not answer
 * soon: it is down, paused, or its model call fails. */
const FAST_FOR_MS = 5 * 60_000

/** Whether a run that a person asked for has no answer yet. */
export const isWaiting = (messages: PMMessage[] = []) =>
  messages.some((m) => m.waiting)

/** How often to read the conversation again. */
export const pollInterval = (messages: PMMessage[] = []) =>
  messages.some(
    (m) => m.waiting && Date.now() - Date.parse(m.created_at) < FAST_FOR_MS,
  )
    ? 5_000
    : 30_000

/** The conversation with the PM agent. */
export function usePMRuns(orgSlug: string, key: string) {
  return useQuery({
    queryFn: ({ signal }) => listPMRuns(orgSlug, key, signal),
    queryKey: queryKeys.initiatives(orgSlug, key, 'pm-runs'),
    refetchInterval: ({ state }) => pollInterval(state.data),
  })
}

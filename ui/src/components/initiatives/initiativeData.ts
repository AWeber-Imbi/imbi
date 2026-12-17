import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { getInitiative, listInitiatives, listPoolShares } from '@/api/endpoints'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'
import { queryKeys } from '@/lib/queryKeys'
import type { Initiative } from '@/types'

export type Level = Initiative['level']

export const LEVELS: readonly Level[] = ['low', 'medium', 'high']

/** The label of an enum value: `at_risk` is "At risk". */
export const labelOf = (value: string) =>
  (value[0].toUpperCase() + value.slice(1)).replace(/_/g, ' ')

/** The page of the initiative `key`, on `tab` when given. */
export const initiativePath = (key: string, ...tab: string[]) =>
  ['/initiatives', ...[key, ...tab].map(encodeURIComponent)].join('/')

/** The part of the tickets that are closed, in percent. */
export const progressOf = (i: Pick<Initiative, 'open_tickets' | 'tickets'>) =>
  i.tickets ? Math.round((100 * (i.tickets - i.open_tickets)) / i.tickets) : 0

export function useInitiative(orgSlug: string, key: string) {
  return useQuery({
    enabled: !!orgSlug && !!key,
    queryFn: ({ signal }) => getInitiative(orgSlug, key, signal),
    queryKey: queryKeys.initiatives(orgSlug, key.toUpperCase()),
  })
}

/**
 * A change of an initiative. It refreshes every initiative of the org,
 * because an initiative also shows the status of those that it waits on,
 * and the tickets, because the level and the status change their order.
 */
export function useInitiativeMutation<T, R>(
  orgSlug: string,
  mutationFn: (value: T) => Promise<R>,
) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn,
    onError: (error) => toast.error(extractApiErrorDetail(error)),
    onSettled: () =>
      Promise.all(
        [
          queryKeys.initiatives(orgSlug),
          queryKeys.tickets(orgSlug),
          queryKeys.ticket(orgSlug),
        ].map((queryKey) => queryClient.invalidateQueries({ queryKey })),
      ),
  })
}

/** The initiatives of the org, or nothing without `initiative:read`. */
export function useInitiatives(orgSlug: string, enabled = true) {
  const canRead = useHasPermission('initiative:read', orgSlug)
  return useQuery({
    enabled: !!orgSlug && canRead && enabled,
    queryFn: ({ signal }) => listInitiatives(orgSlug, signal),
    queryKey: queryKeys.initiatives(orgSlug),
  })
}

/** The shares of a team (a slug), or of all the agents, for 30 days. */
export function usePoolShares(orgSlug: string, team?: string) {
  const canRead = useHasPermission('initiative:read', orgSlug)
  return useQuery({
    enabled: !!orgSlug && canRead,
    queryFn: ({ signal }) => listPoolShares(orgSlug, team, signal),
    // A key has no hyphen, so this is not the key of an initiative.
    queryKey: queryKeys.initiatives(orgSlug, 'pool-shares', team ?? ''),
  })
}

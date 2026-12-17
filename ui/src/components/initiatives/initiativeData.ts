import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { getInitiative, listInitiatives } from '@/api/endpoints'
import { errorMessage } from '@/components/agents/taskQueries'
import { useHasPermission } from '@/hooks/useHasPermission'
import { queryKeys } from '@/lib/queryKeys'
import type { Initiative } from '@/types'

export type Level = Initiative['level']

export const LEVELS: readonly Level[] = ['low', 'medium', 'high']

export const levelLabel = (level: Level) =>
  level[0].toUpperCase() + level.slice(1)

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
 * because an initiative also shows the status of those that it waits on.
 */
export function useInitiativeMutation<T, R>(
  orgSlug: string,
  mutationFn: (value: T) => Promise<R>,
) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn,
    onError: (error) => toast.error(errorMessage(error)),
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: queryKeys.initiatives(orgSlug),
      }),
  })
}

/** The initiatives of the org, or nothing without `initiative:read`. */
export function useInitiatives(orgSlug: string, enabled = true) {
  const canRead = useHasPermission('initiative:read', orgSlug)
  return useQuery({
    enabled: !!orgSlug && canRead && enabled,
    queryFn: ({ signal }) => listInitiatives(orgSlug, signal),
    queryKey: queryKeys.initiatives(orgSlug),
    staleTime: 30_000,
  })
}

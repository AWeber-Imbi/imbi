import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  getInitiative,
  linkInitiativeDocument,
  listInitiativeMergeChecks,
  listInitiatives,
  listPoolShares,
} from '@/api/endpoints'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'
import { queryKeys } from '@/lib/queryKeys'
import type { Initiative, InitiativeStage } from '@/types'

export type Level = Initiative['level']

export const LEVELS: readonly Level[] = ['low', 'medium', 'high']

/** The label of the propose only setting, of an initiative and the org. */
export const PROPOSE_ONLY = 'Propose only: each proposal waits for a person'

/** A ticket limit the API takes: a whole number from 0 to 1000. */
export const isTicketLimit = (text: string) =>
  /^\d{1,4}$/.test(text) && Number(text) <= 1000

/** The label of an enum value: `at_risk` is "At risk". */
export const labelOf = (value: string) =>
  (value[0].toUpperCase() + value.slice(1)).replace(/_/g, ' ')

/** Whether a ticket waits in the stage for a decision (ADR 0039). */
export const isGate = ({ approver, exit }: InitiativeStage) =>
  exit === 'decision' && !!(approver?.agent || approver?.role)

/**
 * The roles that a stage needs and that nobody has. At a gate, the ticket
 * then waits. In another stage, it goes to its owner.
 */
export function emptyRoles({
  roles = {},
  stages = [],
}: Pick<Initiative, 'roles' | 'stages'>): string[] {
  return [
    ...new Set(
      stages.flatMap((s) => {
        const needed = s.approver?.role
          ? [s.approver.role]
          : (s.holder?.roles ?? [])
        return needed.some((role) => roles[role]) ? [] : needed
      }),
    ),
  ]
}

/** The stages that its tickets follow: none while Imbi only records. */
export const processOf = (
  initiative?: Pick<Initiative, 'record_only' | 'stages'>,
) => (initiative?.record_only ? [] : (initiative?.stages ?? []))

/** The page of the initiative `key`, on `tab` when given. */
export const initiativePath = (key: string, ...tab: string[]) =>
  ['/initiatives', ...[key, ...tab].map(encodeURIComponent)].join('/')

/** The part of the tickets that are closed, in percent. */
export const progressOf = (i: Pick<Initiative, 'open_tickets' | 'tickets'>) =>
  i.tickets ? Math.round((100 * (i.tickets - i.open_tickets)) / i.tickets) : 0

export function useInitiative(
  orgSlug: string,
  key: string,
  refetchInterval: false | number = false,
) {
  return useQuery({
    enabled: !!orgSlug && !!key,
    queryFn: ({ signal }) => getInitiative(orgSlug, key, signal),
    queryKey: queryKeys.initiatives(orgSlug, key.toUpperCase()),
    refetchInterval,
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
    // Pending until the refetches end, so a view can wait for them.
    mutationKey: queryKeys.initiatives(orgSlug),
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

/** Link a document to an initiative (A18). Every documents list can show
 * it, so each one refreshes: their keys end in `Documents`. */
export function useLinkInitiativeDocument(orgSlug: string) {
  const queryClient = useQueryClient()
  return useInitiativeMutation(
    orgSlug,
    ({ documentId, key }: { documentId: string; key: string }) =>
      linkInitiativeDocument(orgSlug, key, documentId).then(() =>
        queryClient.invalidateQueries({
          predicate: (q) => String(q.queryKey[0]).endsWith('Documents'),
        }),
      ),
  )
}

/** The shares of a team (a slug), or of all the agents, for 30 days. */
/** The repositories of an initiative where GitHub can merge before an
 * approval. */
export function useMergeChecks(orgSlug: string, key: string) {
  const canRead = useHasPermission('initiative:read', orgSlug)
  return useQuery({
    enabled: !!orgSlug && canRead,
    queryFn: ({ signal }) => listInitiativeMergeChecks(orgSlug, key, signal),
    queryKey: queryKeys.initiatives(orgSlug, key, 'merge-checks'),
  })
}

export function usePoolShares(orgSlug: string, team?: string) {
  const canRead = useHasPermission('initiative:read', orgSlug)
  return useQuery({
    enabled: !!orgSlug && canRead,
    queryFn: ({ signal }) => listPoolShares(orgSlug, team, signal),
    // A key has no hyphen, so this is not the key of an initiative.
    queryKey: queryKeys.initiatives(orgSlug, 'pool-shares', team ?? ''),
  })
}

/**
 * The stage of a ticket in the process of its initiative. `undefined`: the
 * ticket follows no process, or the person cannot read initiatives. `null`:
 * not known yet, also when the request failed.
 */
export function useProcessStage(
  orgSlug: string,
  key: null | string | undefined,
  name: unknown,
) {
  const canRead = useHasPermission('initiative:read', orgSlug)
  const { data, isError, isLoading } = useInitiative(
    orgSlug,
    canRead && name && key ? key : '',
  )
  if (isLoading || (isError && !data)) return null
  const stages = processOf(data)
  const at = stages.findIndex((s) => s.stage === name)
  if (at < 0) return undefined
  const stage = stages[at]
  const role = stage.approver?.role
  return {
    /** The person in the role that decides; `undefined` with no role. */
    approver: role ? (data?.roles?.[role] ?? null) : undefined,
    at,
    /** Where a yes goes; `undefined`: the ticket closes. */
    next: stages.slice(at + 1).find((s) => s.exit !== 'decision' || isGate(s)),
    stage,
    stages,
  }
}

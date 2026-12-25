import { useEffect, useRef } from 'react'

import {
  keepPreviousData,
  type QueryClient,
  type QueryKey,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'

import { ApiError } from '@/api/client'
import {
  countTickets,
  countWaitingTickets,
  getTicket,
  getTicketRelations,
  getTicketSchema,
  listAllTickets,
  listTicketAttachments,
  listTicketEvents,
  listTicketLinks,
  listTicketProjects,
  listTickets,
  replyTicket,
  type TicketListParams,
} from '@/api/endpoints'
import { useAuth } from '@/hooks/useAuth'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useRefetchWhenClosed } from '@/hooks/useRefetchWhenClosed'
import { queryKeys } from '@/lib/queryKeys'
import type { Ticket, TicketEvent } from '@/types'

import { ANY_TICKET } from './taskFilters'

export type TaskReply = ReturnType<typeof useTaskReply>

/** How often a live task reads new events (O4). */
export const EVENT_POLL_MS = 3000

/** How often the inbox and the "waiting on you" count refresh. */
export const LIST_POLL_MS = 15_000

const EVENT_PAGE = 500

/** The tasks in each page of an inbox group. */
export const TASK_PAGE = 50

/** The event types that change the relations of a task. */
const RELATION_EVENTS = new Set([
  'dependency.added',
  'dependency.removed',
  'parent.changed',
  'project.associated',
  'project.dissociated',
])

/** The `detail` text of an API error, or its message. */
export function errorMessage(error: Error): string {
  if (error instanceof ApiError) {
    const detail = (error.data as undefined | { detail?: unknown })?.detail
    if (typeof detail === 'string') return detail
    if (detail && typeof detail === 'object' && 'message' in detail)
      return String(detail.message)
  }
  return error.message
}

/** The query of one page of an inbox group, `TASK_PAGE` tasks from
 * `offset`, so a reveal can fetch the page the list reads. */
export function ticketPageQuery(
  orgSlug: string,
  params: TicketListParams,
  group: NonNullable<TicketListParams['group']>,
  offset: number,
) {
  return {
    queryFn: ({ signal }: { signal: AbortSignal }) =>
      listTickets(
        orgSlug,
        { ...params, group, limit: TASK_PAGE, offset },
        signal,
      ),
    queryKey: queryKeys.tickets(orgSlug, { ...params, group, offset }),
  }
}

/** Every ticket that the filters find, not only the first page. */
export function useAllTickets(orgSlug: string, params: TicketListParams) {
  return useQuery({
    queryFn: ({ signal }) =>
      listAllTickets(orgSlug, { ...params, limit: 100 }, signal),
    queryKey: queryKeys.tickets(orgSlug, { all: true, ...params }),
    refetchInterval: LIST_POLL_MS,
  })
}

/**
 * Whether the caller may change who works the ticket (hand off, reopen)
 * and its attachments:
 * its owner, its assignee, or a holder of `ticket:manage`.
 */
export function useCanChangeTicket(
  orgSlug: string,
  task: Pick<Ticket, 'assignee' | 'owner'>,
): boolean {
  const { user } = useAuth()
  const canManage = useHasPermission('ticket:manage', orgSlug)
  const email = user?.email?.toLowerCase()
  const involved =
    !!email &&
    [task.owner, task.assignee].some((e) => e?.toLowerCase() === email)
  return involved || canManage
}

/**
 * The reply mutation of a task, owned above the views so a pending reply
 * stays pending when the composer remounts.
 */
export function useTaskReply(orgSlug: string, shortId: string) {
  return useTicketMutation(
    orgSlug,
    shortId,
    ({ hold, text }: { hold: boolean; text: string }) =>
      replyTicket(orgSlug, shortId, text.trim(), hold),
  )
}

export function useTicket(orgSlug: string, shortId: string) {
  return useQuery({
    enabled: !!orgSlug && !!shortId,
    queryFn: ({ signal }) => getTicket(orgSlug, shortId, signal),
    queryKey: queryKeys.ticket(orgSlug, shortId),
    // A child ticket or a lost heartbeat changes the agent activity
    // without an event on this ticket; a request writes one.
    refetchInterval: (query) =>
      ['stalled', 'subagent', 'working'].includes(
        query.state.data?.agent_activity ?? '',
      )
        ? LIST_POLL_MS
        : false,
  })
}

export function useTicketAttachments(orgSlug: string, shortId: string) {
  return useQuery({
    queryFn: ({ signal }) => listTicketAttachments(orgSlug, shortId, signal),
    queryKey: queryKeys.ticketAttachments(orgSlug, shortId),
    // The events of a closed ticket do not poll.
    refetchInterval: LIST_POLL_MS,
  })
}

/**
 * The number of tasks in each inbox group. A change of filters keeps
 * the old counts until the new ones come, so the list does not jump.
 */
export function useTicketCounts(orgSlug: string, params: TicketListParams) {
  return useQuery({
    placeholderData: keepPreviousData,
    queryFn: ({ signal }) => countTickets(orgSlug, params, signal),
    queryKey: queryKeys.tickets(orgSlug, { ...params, counts: true }),
    refetchInterval: LIST_POLL_MS,
  })
}

/**
 * The events of a task. Each refetch reads only the events after the
 * newest one in the cache and appends them, so polling is cheap and the
 * page never reloads. Polls while `live`. When `live` stops, reads once
 * more: the close is itself an event, and the task read can see the
 * close before the event read does. With `slow`, polls at the list
 * interval while not `live`, so a comment that another person adds to a
 * closed ticket shows.
 */
export function useTicketEvents(
  orgSlug: string,
  shortId: string,
  live: boolean,
  slow = false,
) {
  const queryClient = useQueryClient()
  const queryKey = queryKeys.ticketEvents(orgSlug, shortId)
  const query = useQuery({
    queryFn: async ({ signal }) => {
      const have = queryClient.getQueryData<TicketEvent[]>(queryKey) ?? []
      const events = [...have]
      for (;;) {
        const page = await listTicketEvents(
          orgSlug,
          shortId,
          events[events.length - 1]?.seq ?? 0,
          EVENT_PAGE,
          signal,
        )
        events.push(...page)
        if (page.length < EVENT_PAGE) break
      }
      return events.length === have.length ? have : events
    },
    queryKey,
    refetchInterval: live ? EVENT_POLL_MS : slow ? LIST_POLL_MS : false,
  })
  useRefetchWhenClosed(live, queryKey, query.refetch)
  // A new event can change the task (status, phase, totals), so the
  // task, the inbox, and the waiting count read it again; a relation
  // event, also the relations; a link event, also the links. Before
  // the first event read, the task reference is the `last_seq` of the
  // cached task, because the task
  // can change between the two reads. The relations do not use that
  // reference: they are a different read, so the first event read
  // refreshes them if it contains a relation event. A move changes the
  // children of the old and new parents and the tree of each ticket in
  // the two trees, so it refreshes the relations of all tickets.
  const data = query.data
  const seenSeq = useRef(0)
  useEffect(() => {
    const lastSeq = data?.[data.length - 1]?.seq ?? 0
    const taskKey = queryKeys.ticket(orgSlug, shortId)
    const previousSeq = seenSeq.current
    const base =
      previousSeq ||
      (queryClient.getQueryData<Ticket>(taskKey)?.last_seq ?? lastSeq)
    const keys: QueryKey[] = []
    if (lastSeq > base)
      keys.push(
        taskKey,
        queryKeys.tickets(orgSlug),
        queryKeys.ticketsWaiting(orgSlug),
      )
    const fresh = data?.filter((e) => e.seq > previousSeq) ?? []
    if (fresh.some((e) => RELATION_EVENTS.has(e.type)))
      keys.push(
        fresh.some((e) => e.type === 'parent.changed')
          ? queryKeys.ticketRelations(orgSlug)
          : queryKeys.ticketRelations(orgSlug, shortId),
        queryKeys.ticketProjects(orgSlug, shortId),
      )
    if (fresh.some((e) => e.type === 'link.added' || e.type === 'link.removed'))
      keys.push(queryKeys.ticketLinks(orgSlug, shortId))
    if (fresh.some((e) => e.type.startsWith('attachment.')))
      keys.push(queryKeys.ticketAttachments(orgSlug, shortId))
    for (const key of keys)
      void queryClient.invalidateQueries({ queryKey: key })
    seenSeq.current = lastSeq
  }, [data, orgSlug, shortId, queryClient])
  return query
}

/**
 * The pages of the inbox groups that `pages` names, as
 * `<group>:<page>`, each `TASK_PAGE` tasks in the order of the inbox.
 */
export function useTicketGroupPages(
  orgSlug: string,
  params: TicketListParams,
  pages: string[],
) {
  return useQueries({
    queries: pages.map((name) => {
      const [group, page] = name.split(':') as [
        NonNullable<TicketListParams['group']>,
        string,
      ]
      return {
        ...ticketPageQuery(orgSlug, params, group, Number(page) * TASK_PAGE),
        refetchInterval: LIST_POLL_MS,
      }
    }),
  })
}

/** A change to the links of a ticket: its links, events, and task read again. */
export function useTicketLinkMutation<T>(
  orgSlug: string,
  mutationFn: (value: T) => Promise<unknown>,
) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn,
    onSettled: () =>
      Promise.all(
        [
          queryKeys.ticketLinks(orgSlug),
          queryKeys.ticketEvents(orgSlug),
          queryKeys.ticket(orgSlug),
        ].map((queryKey) => queryClient.invalidateQueries({ queryKey })),
      ),
  })
}

export function useTicketLinks(orgSlug: string, shortId: string) {
  return useQuery({
    queryFn: ({ signal }) => listTicketLinks(orgSlug, shortId, signal),
    queryKey: queryKeys.ticketLinks(orgSlug, shortId),
    // The events of a closed ticket do not poll, so a link change by
    // another person does not come through them.
    refetchInterval: LIST_POLL_MS,
  })
}

/**
 * A change to a task, then a refresh of the task, its events, the
 * inbox, and the waiting count.
 */
export function useTicketMutation<T>(
  orgSlug: string,
  shortId: string,
  mutationFn: (value: T) => Promise<unknown>,
) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn,
    onSettled: () => refreshTicket(queryClient, orgSlug, shortId),
  })
}

/** Refresh what a change to a ticket can change. */
export const refreshTicket = (
  queryClient: QueryClient,
  orgSlug: string,
  shortId: string,
) =>
  Promise.all(
    [
      queryKeys.ticket(orgSlug, shortId),
      queryKeys.ticketEvents(orgSlug, shortId),
      queryKeys.tickets(orgSlug),
      queryKeys.ticketsWaiting(orgSlug),
      // An initiative shows the number of its open tickets.
      queryKeys.initiatives(orgSlug),
    ].map((queryKey) => queryClient.invalidateQueries({ queryKey })),
  )

/** The schema that says which custom fields the list can filter on. */
export function useTicketFilterSchema(orgSlug: string) {
  return useQuery({
    queryFn: ({ signal }) => getTicketSchema(orgSlug, ANY_TICKET, signal),
    queryKey: queryKeys.ticketSchema(orgSlug, ANY_TICKET),
    staleTime: 60_000,
  })
}

export function useTicketProjects(orgSlug: string, shortId: string) {
  return useQuery({
    queryFn: ({ signal }) => listTicketProjects(orgSlug, shortId, signal),
    queryKey: queryKeys.ticketProjects(orgSlug, shortId),
  })
}

/**
 * A change to the relations of tasks. It writes events on each task in
 * it, so the relations, the events, and the tasks of the org read again.
 * A ticket lists the links of its descendants, so a move changes the
 * links too.
 */
export function useTicketRelationMutation<T>(
  orgSlug: string,
  mutationFn: (value: T) => Promise<unknown>,
) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn,
    onSettled: () =>
      Promise.all(
        [
          queryKeys.ticketRelations(orgSlug),
          queryKeys.ticketLinks(orgSlug),
          queryKeys.ticketProjects(orgSlug),
          queryKeys.ticketEvents(orgSlug),
          queryKeys.ticket(orgSlug),
        ].map((queryKey) => queryClient.invalidateQueries({ queryKey })),
      ),
  })
}

export function useTicketRelations(orgSlug: string, shortId: string) {
  return useQuery({
    queryFn: ({ signal }) => getTicketRelations(orgSlug, shortId, signal),
    queryKey: queryKeys.ticketRelations(orgSlug, shortId),
    // A move of another ticket under this one emits no event here.
    refetchInterval: LIST_POLL_MS,
  })
}

export function useTickets(orgSlug: string, params: TicketListParams) {
  return useQuery({
    queryFn: ({ signal }) => listTickets(orgSlug, params, signal),
    queryKey: queryKeys.tickets(orgSlug, params),
    refetchInterval: LIST_POLL_MS,
  })
}

/**
 * The number of items that wait on the caller, for the badge. It polls
 * the count only, not the lists.
 */
export function useWaitingTaskCount(orgSlug: string | undefined) {
  const canRead = useHasPermission('ticket:read', orgSlug)
  return useQuery({
    enabled: !!orgSlug && canRead,
    queryFn: ({ signal }) => countWaitingTickets(orgSlug!, signal),
    queryKey: queryKeys.ticketsWaiting(orgSlug ?? ''),
    refetchInterval: LIST_POLL_MS,
    select: (data) => data.count,
  })
}

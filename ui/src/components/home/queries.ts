import { useQuery } from '@tanstack/react-query'

import {
  countTickets,
  getDashboardMetrics,
  getDeploymentMetrics,
  getMonthlyImprovement,
  getOrgPendingDeployPullRequests,
  getProjectsSlim,
  getWorkNext,
  listAllTickets,
  listTickets,
  listTicketTodo,
} from '@/api/endpoints'
import { useOrgEnvironments } from '@/components/agents/agentQueries'
import { useTeamScoreRollup } from '@/components/teams/teamData'
import { useAuth } from '@/hooks/useAuth'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useTeams } from '@/hooks/useOrgResources'
import { queryKeys } from '@/lib/queryKeys'
import type { TicketStatus } from '@/types'

import { previousMonth } from './overviewMath'

const POLL_MS = 60_000
// Only the total and the oldest merge are read; the API sorts by
// merged_at, oldest first, so one row is enough.
const PENDING_LIMIT = 1

/**
 * Releases, events, ops log entries and pull requests per day of the
 * organization, 7 days.
 */
export function useActivityMetrics(orgSlug: string, enabled: boolean) {
  return useQuery({
    enabled,
    queryFn: ({ signal }) => getDashboardMetrics(orgSlug, signal),
    queryKey: ['activityMetrics', orgSlug],
    // The series count whole days, so they change slowly.
    refetchInterval: 5 * POLL_MS,
  })
}

/** Deploys per day and environment, last 7 days in the user's zone. */
export function useDeploymentMetrics(orgSlug: string, enabled: boolean) {
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone
  return useQuery({
    enabled,
    queryFn: ({ signal }) =>
      getDeploymentMetrics(orgSlug, { days: 7, tz }, signal),
    queryKey: ['deploymentMetrics', orgSlug, 7, tz],
    refetchInterval: POLL_MS,
  })
}

/** A map of environment slug to name; the slug when the name is unknown. */
export function useEnvironmentName(orgSlug: string) {
  const { data = [] } = useOrgEnvironments(orgSlug)
  const names = new Map(data.map((e) => [e.slug, e.name]))
  return (slug: string) => names.get(slug) ?? slug
}

/** What the user can read, for the panels of the Overview tab. */
export function useOverviewAccess(orgSlug: string) {
  return {
    deploys: useHasPermission('operations_log:read', orgSlug),
    projects: useHasPermission('project:read', orgSlug),
    tickets: useHasPermission('ticket:read', orgSlug),
  }
}

/** Merged agent PRs not in a terminal environment, oldest first. */
export function usePendingDeploys(orgSlug: string, enabled: boolean) {
  return useQuery({
    enabled,
    queryFn: ({ signal }) =>
      getOrgPendingDeployPullRequests(
        orgSlug,
        { bots: true, limit: PENDING_LIMIT },
        signal,
      ),
    queryKey: ['pendingDeploy', orgSlug, 'bots', PENDING_LIMIT],
    staleTime: POLL_MS,
  })
}

/** The newest tickets, for Recent runs. */
export function useRecentTickets(orgSlug: string, enabled: boolean) {
  return useQuery({
    enabled,
    queryFn: ({ signal }) => listTickets(orgSlug, { limit: 20 }, signal),
    queryKey: queryKeys.tickets(orgSlug, { limit: 20 }),
    refetchInterval: POLL_MS,
  })
}

/** Score rollup by team, last month against the month before, teams. */
export function useTeamHealth(orgSlug: string, enabled: boolean) {
  const { month, year } = previousMonth(new Date())
  const rollup = useTeamScoreRollup(orgSlug, enabled)
  const monthly = useQuery({
    enabled,
    queryFn: ({ signal }) =>
      getMonthlyImprovement({ month, org: orgSlug, year }, signal),
    queryKey: ['monthlyImprovement', orgSlug, year, month],
    staleTime: 120_000,
  })
  const teams = useTeams(orgSlug, { enabled })
  return { month, monthly, rollup, teams, year }
}

/** Org-wide ticket counts by inbox group, and agents running now. */
export function useTicketFigures(orgSlug: string, enabled: boolean) {
  const all = useQuery({
    enabled,
    queryFn: ({ signal }) => countTickets(orgSlug, {}, signal),
    queryKey: queryKeys.tickets(orgSlug, { counts: true }),
    refetchInterval: POLL_MS,
  })
  // `running` without a status filter also has person `in_progress`.
  const running = useQuery({
    enabled,
    queryFn: ({ signal }) =>
      countTickets(orgSlug, { status: ['running'] }, signal),
    queryKey: queryKeys.tickets(orgSlug, { counts: true, status: 'running' }),
    refetchInterval: POLL_MS,
  })
  // The same filter as the `?state=blocked` list that Waiting links to.
  const waiting = useQuery({
    enabled,
    queryFn: ({ signal }) =>
      countTickets(orgSlug, { status: ['blocked'] }, signal),
    queryKey: queryKeys.tickets(orgSlug, { counts: true, status: 'blocked' }),
    refetchInterval: POLL_MS,
  })
  return { all, running, waiting }
}

/** The tickets that wait on the caller, in the order to do them. */
export function useTodo(orgSlug: string, enabled: boolean) {
  return useQuery({
    enabled,
    queryFn: ({ signal }) => listTicketTodo(orgSlug, signal),
    // Under `tickets`, so every ticket mutation refreshes it.
    queryKey: queryKeys.tickets(orgSlug, { todo: true }),
    refetchInterval: POLL_MS,
  })
}

/** The ticket to offer when nothing in To do is past its target. */
export function useWorkNext(orgSlug: string, enabled: boolean) {
  return useQuery({
    enabled,
    queryFn: ({ signal }) => getWorkNext(orgSlug, signal),
    queryKey: queryKeys.tickets(orgSlug, { next: true }),
    refetchInterval: POLL_MS,
  })
}

// ponytail: the caller's lists are read whole, 100 rows a request (the
// API maximum). Thousands of rows mean many requests on each poll; page
// in the UI if a list gets that long.
const LIST_LIMIT = 100

const OPEN_STATUSES: TicketStatus[] = [
  'held',
  'queued',
  'running',
  'paused',
  'open',
  'in_progress',
  'needs_review',
  'blocked',
]

/**
 * The caller's backlog for the Rank panel: the queued tickets they own
 * or are assigned, ranked first and in rank order.
 */
export function useBacklog(orgSlug: string, enabled: boolean) {
  const caller = useCaller()
  const params = { group: 'queued', involved: true, limit: LIST_LIMIT } as const
  return useQuery({
    enabled,
    queryFn: ({ signal }) => listAllTickets(orgSlug, params, signal),
    queryKey: queryKeys.tickets(orgSlug, params, caller),
  })
}

/** The open tickets the caller handed off, for Handed off. */
export function useHandedOffTickets(orgSlug: string, enabled: boolean) {
  const caller = useCaller()
  const params = {
    handed_off: true,
    limit: LIST_LIMIT,
    status: OPEN_STATUSES,
  }
  return useQuery({
    enabled,
    queryFn: ({ signal }) => listAllTickets(orgSlug, params, signal),
    queryKey: queryKeys.tickets(orgSlug, params, caller),
    refetchInterval: POLL_MS,
  })
}

/** The projects of the organization with their scores. */
export function useProjectScores(orgSlug: string, enabled: boolean) {
  return useQuery({
    enabled,
    queryFn: ({ signal }) => getProjectsSlim(orgSlug, signal),
    queryKey: queryKeys.projectsSlim(orgSlug),
  })
}

/**
 * The caller, for the keys of the lists that the server filters by the
 * caller, so a second user in the same browser does not see them.
 */
function useCaller() {
  return { caller: useAuth().user?.email ?? '' }
}

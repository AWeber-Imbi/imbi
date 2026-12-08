import { useQuery } from '@tanstack/react-query'

import {
  countTickets,
  getDashboardMetrics,
  getDeploymentMetrics,
  getMonthlyImprovement,
  getOrgPendingDeployPullRequests,
  getProjectsSlim,
  getScoreRollup,
  listTeams,
  listTickets,
  listTicketTodo,
} from '@/api/endpoints'
import { useOrgEnvironments } from '@/components/agents/agentQueries'
import { useHasPermission } from '@/hooks/useHasPermission'
import { queryKeys } from '@/lib/queryKeys'

import { previousMonth } from './overviewMath'

const POLL_MS = 60_000
// ponytail: the waiting list reads the first 100 tickets, as Agents ›
// Overview does; a server aggregate if an org has more.
const WAITING_LIMIT = 100
// The pending-deploy API returns at most 500 rows (oldest first).
const PENDING_LIMIT = 500

/**
 * Releases, events, ops log entries and pull requests per day, 7 days,
 * over all of the user's organizations. The route is for platform
 * administrators (`admin:dashboard:read`).
 */
export function useActivityMetrics(orgSlug: string, enabled: boolean) {
  return useQuery({
    enabled,
    queryFn: ({ signal }) => getDashboardMetrics(orgSlug, signal),
    queryKey: ['activityMetrics', orgSlug],
    refetchInterval: POLL_MS,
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
    // A platform permission, so no organization.
    platform: useHasPermission('admin:dashboard:read'),
    projects: useHasPermission('project:read', orgSlug),
    tickets: useHasPermission('ticket:read', orgSlug),
  }
}

/** Merged agent PRs not in a terminal environment, and the user's. */
export function usePendingDeploys(orgSlug: string, enabled: boolean) {
  const agents = useQuery({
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
  const mine = useQuery({
    enabled,
    queryFn: ({ signal }) =>
      getOrgPendingDeployPullRequests(
        orgSlug,
        { author: '@me', limit: 1 },
        signal,
      ),
    queryKey: ['pendingDeploy', orgSlug, '@me', 1],
    staleTime: POLL_MS,
  })
  return { agents, mine }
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
  const rollup = useQuery({
    enabled,
    queryFn: ({ signal }) => getScoreRollup(orgSlug, 'team', signal),
    queryKey: ['scoreRollup', orgSlug, 'team'],
    staleTime: 120_000,
  })
  const monthly = useQuery({
    enabled,
    queryFn: ({ signal }) =>
      getMonthlyImprovement({ month, org: orgSlug, year }, signal),
    queryKey: ['monthlyImprovement', orgSlug, year, month],
    staleTime: 120_000,
  })
  const teams = useQuery({
    enabled,
    queryFn: ({ signal }) => listTeams(orgSlug, signal),
    queryKey: ['teams', orgSlug],
    staleTime: 120_000,
  })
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
  return { all, running }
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

/** Tickets that wait on a person, oldest wait first. */
export function useWaitingTickets(orgSlug: string, enabled: boolean) {
  return useQuery({
    enabled,
    queryFn: ({ signal }) =>
      listTickets(orgSlug, { group: 'input', limit: WAITING_LIMIT }, signal),
    queryKey: queryKeys.tickets(orgSlug, {
      group: 'input',
      limit: WAITING_LIMIT,
    }),
    refetchInterval: POLL_MS,
  })
}

// ponytail: the caller's newest 100 owned tickets, and the first 100 of
// the org backlog (100 is the API maximum); a server filter if a
// backlog grows past that.
const LIST_LIMIT = 100

/** The org backlog (the queued inbox group), for the Rank panel. */
export function useBacklog(orgSlug: string, enabled: boolean) {
  return useQuery({
    enabled,
    queryFn: ({ signal }) =>
      listTickets(orgSlug, { group: 'queued', limit: LIST_LIMIT }, signal),
    queryKey: queryKeys.tickets(orgSlug, {
      group: 'queued',
      limit: LIST_LIMIT,
    }),
  })
}

/** The open tickets the caller owns, for Handed off. */
export function useOwnedTickets(orgSlug: string, enabled: boolean) {
  return useQuery({
    enabled,
    queryFn: ({ signal }) =>
      listTickets(orgSlug, { limit: LIST_LIMIT, mine: true }, signal),
    queryKey: queryKeys.tickets(orgSlug, { limit: LIST_LIMIT, mine: true }),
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

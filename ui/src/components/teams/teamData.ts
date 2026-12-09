import { useQueries, useQuery } from '@tanstack/react-query'

import {
  countTickets,
  getScoreHistoryByTeam,
  getScoreRollup,
  getTeamMembers,
} from '@/api/endpoints'
import { usePullRequestCounts } from '@/api/pullRequestCounts'
import { useAgentList } from '@/components/agents/agentQueries'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useTeams } from '@/hooks/useOrgResources'
import type { TicketCounts } from '@/types'

const DAY_MS = 24 * 60 * 60 * 1000

/** What the Teams list and a team page show of one team. */
export interface TeamStats {
  agents: number
  members: number
  openPrs: number
  openTickets: null | number
  projects: number
  score: null | number
  /** Score change over 30 days; null without two points. */
  trend: null | number
  unshipped: number
  /** Open tickets that wait on a person. */
  waiting: null | number
}

/** Open tickets: every inbox group but closed. */
export const openTickets = (c: TicketCounts) =>
  c.input + c.running + c.paused + c.queued

/** The score change of each team (by slug) over the last 30 days. */
export function trendsByTeam(
  series: { key: string; points: { score: number }[] }[],
): Map<string, number> {
  const result = new Map<string, number>()
  for (const s of series) {
    if (s.points.length < 2) continue
    const delta = s.points[s.points.length - 1].score - s.points[0].score
    result.set(s.key, Math.round(delta))
  }
  return result
}

/** The members of one team. */
export function useTeamMembers(orgSlug: string, slug: string) {
  return useQuery({
    enabled: !!orgSlug && !!slug,
    queryFn: ({ signal }) => getTeamMembers(orgSlug, slug, signal),
    queryKey: ['teams', orgSlug, slug, 'members'],
  })
}

/** The average score of each team of the organization. */
export function useTeamScoreRollup(orgSlug: string, enabled = true) {
  return useQuery({
    enabled: !!orgSlug && enabled,
    queryFn: ({ signal }) => getScoreRollup(orgSlug, 'team', signal),
    queryKey: ['scoreRollup', orgSlug, 'team'],
    staleTime: 120_000,
  })
}

/**
 * The teams of the organization and their stats. Each source loads on
 * its own; a column whose source is missing or forbidden stays null or 0.
 * With ``only``, ticket counts load for that team alone (a team page);
 * the other teams' ticket columns stay null.
 */
// fallow-ignore-next-line complexity
export function useTeamStats(orgSlug: string, only?: string) {
  const enabled = !!orgSlug
  const canTickets = useHasPermission('ticket:read', orgSlug)
  const teamsQuery = useTeams(orgSlug)
  const rollup = useTeamScoreRollup(orgSlug)
  const history = useQuery({
    enabled,
    queryFn: ({ signal }) =>
      getScoreHistoryByTeam(
        {
          from: new Date(Date.now() - 30 * DAY_MS).toISOString(),
          granularity: 'day',
          org: orgSlug,
        },
        signal,
      ),
    queryKey: ['scoreHistoryByTeam', orgSlug, 30],
  })
  const prCounts = usePullRequestCounts(orgSlug)
  const agents = useAgentList(orgSlug)
  const teams = teamsQuery.data ?? []
  // ponytail: one counts call per team; add a team group-by to the
  // counts endpoint if organizations grow past a few dozen teams.
  const counted = only ? teams.filter((t) => t.slug === only) : teams
  const tickets = useQueries({
    queries: counted.map((t) => ({
      enabled: enabled && canTickets,
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        countTickets(orgSlug, { team: [t.slug] }, signal),
      queryKey: ['ticketCounts', orgSlug, 'team', t.slug],
    })),
  })

  const scores = new Map((rollup.data ?? []).map((r) => [r.key, r.avg_score]))
  const trends = trendsByTeam(history.data?.teams ?? [])
  const prs = new Map((prCounts.data?.teams ?? []).map((c) => [c.team_slug, c]))
  const stats = new Map<string, TeamStats>()
  const countsBySlug = new Map(
    counted.map((t, i) => [t.slug, tickets[i]?.data]),
  )
  teams.forEach((t) => {
    const counts = countsBySlug.get(t.slug)
    stats.set(t.slug, {
      agents: (agents.data ?? []).filter((a) => a.team?.slug === t.slug).length,
      members: t.relationships?.members?.count ?? 0,
      openPrs: prs.get(t.slug)?.open ?? 0,
      openTickets: counts ? openTickets(counts) : null,
      projects: t.relationships?.projects?.count ?? 0,
      score: scores.get(t.slug) ?? null,
      trend: trends.get(t.slug) ?? null,
      unshipped: prs.get(t.slug)?.unshipped ?? 0,
      waiting: counts ? counts.input : null,
    })
  })
  return {
    agents: agents.data ?? [],
    error: teamsQuery.error,
    isLoading: teamsQuery.isLoading,
    prCounts: prCounts.data,
    stats,
    teams,
  }
}

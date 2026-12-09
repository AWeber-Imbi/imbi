import type { ReactElement } from 'react'

import { Link } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'

import { getPullRequestCounts } from '@/api/pullRequestCounts'
import { formatMoney } from '@/components/agents/agentDraft'
import { useAgentUsage } from '@/components/agents/agentQueries'
import { ticketsPath } from '@/components/agents/agentsNav'
import { formatCount, sumTotals } from '@/components/agents/agentUsage'
import { Sk } from '@/components/ui/skeleton'
import { StatCard } from '@/components/ui/stat-card'
import { IconTooltip } from '@/components/ui/tooltip'
import { useRecentDeployments } from '@/hooks/useRecentDeployments'

import { BusiestAgents } from './BusiestAgents'
import {
  buildSummary,
  daysSince,
  healthChanges,
  MONTH_NAMES,
  type SummaryFigures,
  teamHealthRows,
} from './overviewMath'
import { ProjectHealth } from './ProjectHealth'
import {
  useActivityMetrics,
  useDeploymentMetrics,
  useEnvironmentName,
  useOverviewAccess,
  usePendingDeploys,
  useTeamHealth,
  useTicketFigures,
} from './queries'
import { RecentRuns } from './RecentRuns'
import { ReleasesByEnvironment } from './ReleasesByEnvironment'
import { Resources } from './Resources'

const CATALOG = 'Catalog activity'

interface Group {
  items: {
    hint?: string
    label: string
    to?: string
    /** Undefined while it loads, null when it failed. */
    value: null | string | undefined
  }[]
  note: string
  title: string
}

/** Home › Overview: the organization at a glance. */
export function Overview({ orgSlug }: { orgSlug: string }) {
  const { access, groups, loading, summary } = useFigures(orgSlug)
  const text = buildSummary(summary)
  return (
    <section aria-label="Overview" className="flex flex-col gap-6">
      {loading ? (
        // A text line of the sentence's height, so nothing moves.
        <p aria-busy aria-label="Summary" className="m-0 text-sm">
          <Sk
            line
            style={{ display: 'inline-block', verticalAlign: 'middle' }}
            w="60%"
          />
        </p>
      ) : (
        text && <p className="text-secondary m-0 text-sm">{text}</p>
      )}
      {groups.length > 0 && (
        <section
          aria-label="Metrics"
          className="grid grid-cols-[repeat(auto-fit,minmax(340px,1fr))] gap-6 max-[1079px]:grid-cols-1"
        >
          {groups.map((g) => (
            <MetricGroup key={g.title} {...g} />
          ))}
        </section>
      )}
      <div className="flex flex-wrap items-stretch gap-6">
        {access.tickets && (
          <div className="flex min-w-0 flex-[999_1_640px] flex-col">
            <RecentRuns orgSlug={orgSlug} />
          </div>
        )}
        <div className="flex min-w-0 flex-[1_1_400px] flex-col gap-6">
          {access.projects && <ProjectHealth orgSlug={orgSlug} />}
          {access.deploys && <ReleasesByEnvironment orgSlug={orgSlug} />}
        </div>
      </div>
      <div className="flex flex-wrap items-stretch gap-6">
        {access.tickets && (
          <div className="flex min-w-0 flex-[999_1_640px] flex-col">
            <BusiestAgents orgSlug={orgSlug} />
          </div>
        )}
        <div className="flex min-w-0 flex-[1_1_400px] flex-col">
          <Resources />
        </div>
      </div>
    </section>
  )
}

/** A stat card, or its skeleton while the value loads. */
function FigureCard({
  label,
  value,
}: Pick<Group['items'][number], 'label' | 'value'>) {
  if (value !== undefined)
    return <StatCard label={label} value={value ?? '—'} />
  // The shell of StatCard, with the value as a skeleton of its height.
  return (
    <div
      aria-busy
      className="border-tertiary bg-primary rounded-lg border p-[18px]"
    >
      <div className="text-overline text-tertiary tracking-wide uppercase">
        {label}
      </div>
      <div className="mt-2 font-mono text-[28px] leading-none">
        <Sk h={20} style={{ display: 'inline-block' }} w={48} />
      </div>
    </div>
  )
}

/** The full name of a figure with a short label, as a tooltip. */
function Hint({ children, hint }: { children: ReactElement; hint?: string }) {
  return hint ? <IconTooltip label={hint}>{children}</IconTooltip> : children
}

/**
 * A titled group of figures: a 2-column grid of stat cards, or, for
 * Catalog activity, one card with a row per figure. Below 1080px the
 * groups stack and each puts its figures in one line (two by two on a
 * phone).
 */
function MetricGroup({ items, note, title }: Group) {
  return (
    <section aria-label={title} className="flex min-w-0 flex-col gap-2.5">
      <div className="flex items-baseline gap-2">
        <h2 className="m-0 text-sm font-semibold">{title}</h2>
        <span className="text-tertiary text-xs">{note}</span>
      </div>
      {title === CATALOG ? (
        <div className="border-tertiary bg-primary flex flex-1 flex-col justify-around rounded-lg border px-[18px] py-1.5 max-[1079px]:grid max-[1079px]:grid-cols-2 sm:max-[1079px]:flex sm:max-[1079px]:flex-row">
          {items.map((i) => (
            <Hint hint={i.hint} key={i.label}>
              <div
                aria-busy={i.value === undefined || undefined}
                aria-label={i.hint && `${i.hint}: ${i.value ?? ''}`}
                className="flex items-baseline justify-between border-t py-2.5 first:border-t-0 max-[1079px]:min-w-0 max-[1079px]:flex-col max-[1079px]:items-start max-[1079px]:gap-2 max-[1079px]:border-t-0 sm:max-[1079px]:flex-1 sm:max-[1079px]:border-l sm:max-[1079px]:px-3 first:sm:max-[1079px]:border-l-0 first:sm:max-[1079px]:pl-0"
                role={i.hint && 'group'}
              >
                <span className="text-overline text-tertiary uppercase">
                  {i.label}
                </span>
                {i.value === undefined ? (
                  <span className="font-mono text-[22px] leading-none">
                    <Sk h={16} style={{ display: 'inline-block' }} w={40} />
                  </span>
                ) : (
                  <span className="font-mono text-[22px] leading-none tabular-nums">
                    {i.value ?? '—'}
                  </span>
                )}
              </div>
            </Hint>
          ))}
        </div>
      ) : (
        <div className="grid grid-cols-2 gap-3 sm:max-[1079px]:flex">
          {items.map(({ hint, label, to, value }) => (
            <Hint hint={hint} key={label}>
              {to ? (
                <Link
                  aria-label={hint && `${hint}: ${value ?? ''}`}
                  className="focus-visible:ring-ring hover:[&>div]:border-secondary rounded-lg focus-visible:ring-2 focus-visible:outline-none max-[1079px]:min-w-0 sm:max-[1079px]:flex-1"
                  to={to}
                >
                  <FigureCard label={label} value={value} />
                </Link>
              ) : (
                <div className="max-[1079px]:min-w-0 sm:max-[1079px]:flex-1">
                  <FigureCard label={label} value={value} />
                </div>
              )}
            </Hint>
          ))}
        </div>
      )}
    </section>
  )
}

/** Running, waiting, runs and spend. */
function useAgentsGroup(orgSlug: string, canRead: boolean) {
  const tickets = useTicketFigures(orgSlug, canRead)
  const usage = useAgentUsage(orgSlug)
  const summary: SummaryFigures = {}
  const counts = tickets.all.data
  const running = tickets.running.data?.running
  if (running != null && counts) {
    summary.running = running
    summary.waiting = counts.input
  }
  const runs = usage.data && sumTotals(usage.data.agents).tasks
  if (runs != null) summary.runs = runs
  const group: Group = {
    items: canRead
      ? [
          {
            label: 'Running',
            value: valueOf(tickets.running, (d) => formatCount(d.running)),
          },
          {
            hint: 'Waiting on people: tickets that need input',
            label: 'Waiting',
            // ponytail: the Needs input filter; needs_review tickets also
            // count here but have no state filter on the list.
            to: `${ticketsPath()}?state=blocked`,
            value: valueOf(tickets.all, (d) => formatCount(d.input)),
          },
          { label: 'Runs', value: valueOf(usage, () => formatCount(runs!)) },
          {
            hint: 'Spend, month to date',
            label: 'Spend',
            value: valueOf(usage, (d) =>
              formatMoney(
                Object.values(d.month_to_date).reduce(
                  (n, v) => n + Number(v),
                  0,
                ),
              ),
            ),
          },
        ]
      : [],
    note: counts ? `30 days · ${formatCount(counts.queued)} queued` : '30 days',
    title: 'Agents',
  }
  const loading =
    canRead &&
    (tickets.all.isPending || tickets.running.isPending || usage.isPending)
  return { group, loading, summary }
}

/** The organization-wide activity figures; platform admins only. */
function useCatalogGroup(orgSlug: string, canRead: boolean): Group {
  const metrics = useActivityMetrics(orgSlug, canRead)
  // Deployments are the Releases figure of Delivery, from the same rows.
  const series = [
    ['Versions', 'New versions', 'releases'],
    ['Events', undefined, 'events'],
    ['Ops log', 'Ops log entries', 'ops_log'],
    // The PRs created in the window, drafts left out.
    ['PRs opened', 'PRs opened', 'pull_requests'],
  ] as const
  return {
    items: canRead
      ? series.map(([label, hint, key]) => ({
          hint,
          label,
          value: valueOf(metrics, (d) => formatCount(d[key].total)),
        }))
      : [],
    note: '7 days · all organizations',
    title: CATALOG,
  }
}

/** Unshipped agent PRs, open PRs, releases and open deploys. */
function useDeliveryGroup(
  orgSlug: string,
  access: { deploys: boolean; projects: boolean },
) {
  const metrics = useDeploymentMetrics(orgSlug, access.deploys)
  // An empty slug keeps the query off for a user who cannot read deploys.
  const deploys = useRecentDeployments(access.deploys ? orgSlug : '', 50)
  const pending = usePendingDeploys(orgSlug, access.projects)
  const prCounts = usePullRequestCounts(orgSlug, access.projects)
  const envName = useEnvironmentName(orgSlug)
  const summary: SummaryFigures = {}
  const unshipped =
    pending.data && (pending.data.total ?? pending.data.data.length)
  if (pending.data && unshipped != null) {
    const oldest = pending.data.data[0]
    summary.unshipped = {
      oldestDays: oldest
        ? daysSince(oldest.merged_at, pending.dataUpdatedAt)
        : null,
      total: unshipped,
    }
  }
  const envs = metrics.data?.environments
  const releases = envs?.reduce((n, e) => n + e.total, 0)
  if (envs && releases != null) {
    summary.releases = {
      top: envs[0] && { name: envName(envs[0].slug), total: envs[0].total },
      total: releases,
    }
  }
  const items: Group['items'] = []
  if (access.projects)
    items.push(
      {
        label: 'Unshipped',
        to: '/deployments',
        value: valueOf(pending, () => formatCount(unshipped!)),
      },
      {
        label: 'Open PRs',
        // The filter of the Open PRs chip on Projects.
        to: '/projects?has_open_prs=1',
        value: valueOf(prCounts, (d) =>
          formatCount(d.projects.reduce((n, p) => n + p.open, 0)),
        ),
      },
    )
  if (access.deploys)
    items.push(
      {
        label: 'Releases',
        value: valueOf(metrics, () => formatCount(releases!)),
      },
      {
        label: 'Deploying',
        to: '/deployments/pipeline?status=deploying',
        // ponytail: counts open deploys in the newest 50 only.
        value: valueOf(deploys, (d) =>
          formatCount(d.filter((x) => x.completed_at == null).length),
        ),
      },
    )
  const loading =
    (access.projects && pending.isPending) ||
    (access.deploys && metrics.isPending)
  return {
    group: { items, note: '7 days', title: 'Delivery' },
    loading,
    summary,
  }
}

/**
 * The figures of the summary and the metric groups. Each query runs only
 * when the user can read it, and a group with no figure the user can
 * read is left out. `loading` is true while a figure of the summary
 * loads.
 */
function useFigures(orgSlug: string) {
  const access = useOverviewAccess(orgSlug)
  const agents = useAgentsGroup(orgSlug, access.tickets)
  const delivery = useDeliveryGroup(orgSlug, access)
  const catalog = useCatalogGroup(orgSlug, access.platform)
  const health = useHealthSummary(orgSlug, access.projects)
  const summary: SummaryFigures = { ...agents.summary, ...delivery.summary }
  if (health.health) summary.health = health.health
  const groups = [agents.group, delivery.group, catalog].filter(
    (g) => g.items.length > 0,
  )
  const loading = agents.loading || delivery.loading || health.loading
  return { access, groups, loading, summary }
}

/** The teams whose score fell and rose most last month. */
function useHealthSummary(orgSlug: string, canRead: boolean) {
  const { month, monthly, rollup, teams } = useTeamHealth(orgSlug, canRead)
  const loading =
    canRead && (rollup.isPending || monthly.isPending || teams.isPending)
  if (!rollup.data || !monthly.data || !teams.data) return { loading }
  const { fell, rose } = healthChanges(
    teamHealthRows(rollup.data, monthly.data, teams.data),
  )
  return { health: { fell, month: MONTH_NAMES[month - 1], rose }, loading }
}

/**
 * Open PRs and unshipped merges of the organization by project, drafts
 * and archived projects left out: the counts of the Open PRs chip on
 * Projects and of the Deployments tabs.
 */
function usePullRequestCounts(orgSlug: string, canRead: boolean) {
  return useQuery({
    enabled: canRead,
    queryFn: ({ signal }) => getPullRequestCounts(orgSlug, signal),
    queryKey: ['pullRequestCounts', orgSlug],
  })
}

/**
 * The text of a figure from its query: undefined while it loads (a
 * skeleton), null when it failed (a dash).
 */
function valueOf<T>(
  query: { data: T | undefined; isPending: boolean },
  text: (data: T) => string,
): null | string | undefined {
  if (query.data !== undefined) return text(query.data)
  return query.isPending ? undefined : null
}

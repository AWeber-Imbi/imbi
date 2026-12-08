import type { ReactElement } from 'react'

import { Link } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'

import { getPullRequestCounts } from '@/api/pullRequestCounts'
import { formatMoney } from '@/components/agents/agentDraft'
import { useAgentUsage } from '@/components/agents/agentQueries'
import { ticketsPath } from '@/components/agents/agentsNav'
import { formatCount, sumTotals } from '@/components/agents/agentUsage'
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
  items: { hint?: string; label: string; to?: string; value: string }[]
  note: string
  title: string
}

/** Home › Overview: the organization at a glance. */
export function Overview({ orgSlug }: { orgSlug: string }) {
  const { access, groups, summary } = useFigures(orgSlug)
  const text = buildSummary(summary)
  return (
    <section aria-label="Overview" className="flex flex-col gap-6">
      {text && <p className="text-secondary m-0 text-sm">{text}</p>}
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
                aria-label={i.hint && `${i.hint}: ${i.value}`}
                className="flex items-baseline justify-between border-t py-2.5 first:border-t-0 max-[1079px]:min-w-0 max-[1079px]:flex-col max-[1079px]:items-start max-[1079px]:gap-2 max-[1079px]:border-t-0 sm:max-[1079px]:flex-1 sm:max-[1079px]:border-l sm:max-[1079px]:px-3 first:sm:max-[1079px]:border-l-0 first:sm:max-[1079px]:pl-0"
                role={i.hint && 'group'}
              >
                <span className="text-overline text-tertiary uppercase">
                  {i.label}
                </span>
                <span className="font-mono text-[22px] leading-none tabular-nums">
                  {i.value}
                </span>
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
                  aria-label={hint && `${hint}: ${value}`}
                  className="focus-visible:ring-ring hover:[&>div]:border-secondary rounded-lg focus-visible:ring-2 focus-visible:outline-none max-[1079px]:min-w-0 sm:max-[1079px]:flex-1"
                  to={to}
                >
                  <StatCard label={label} value={value} />
                </Link>
              ) : (
                <div className="max-[1079px]:min-w-0 sm:max-[1079px]:flex-1">
                  <StatCard label={label} value={value} />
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
function useAgentsGroup(orgSlug: string, canReadTickets: boolean) {
  const tickets = useTicketFigures(orgSlug, canReadTickets)
  const usage = useAgentUsage(orgSlug)
  const summary: SummaryFigures = {}
  const group: Group = { items: [], note: '30 days', title: 'Agents' }
  const running = tickets.running.data?.running
  const counts = tickets.all.data
  if (running != null && counts) {
    summary.running = running
    summary.waiting = counts.input
    group.note = `30 days · ${formatCount(counts.queued)} queued`
    group.items.push(
      { label: 'Running', value: formatCount(running) },
      {
        hint: 'Waiting on people: tickets that need input',
        label: 'Waiting',
        // ponytail: the Needs input filter; needs_review tickets also
        // count here but have no state filter on the list.
        to: `${ticketsPath()}?state=blocked`,
        value: formatCount(counts.input),
      },
    )
  }
  if (usage.data) {
    const runs = sumTotals(usage.data.agents).tasks
    summary.runs = runs
    const mtd = Object.values(usage.data.month_to_date).reduce(
      (n, v) => n + Number(v),
      0,
    )
    group.items.push(
      { label: 'Runs', value: formatCount(runs) },
      { hint: 'Spend, month to date', label: 'Spend', value: formatMoney(mtd) },
    )
  }
  return { group, summary }
}

/** The organization-wide activity figures; platform admins only. */
function useCatalogGroup(orgSlug: string, canRead: boolean): Group {
  const { data } = useActivityMetrics(orgSlug, canRead)
  // Deployments are the Releases figure of Delivery, from the same rows.
  const series = data
    ? ([
        ['Versions', 'New versions', data.releases],
        ['Events', undefined, data.events],
        ['Ops log', 'Ops log entries', data.ops_log],
        ['PRs', 'Pull requests', data.pull_requests],
      ] as const)
    : []
  return {
    items: series.map(([label, hint, s]) => ({
      hint,
      label,
      value: formatCount(s.total),
    })),
    note: '7 days · all organizations',
    title: CATALOG,
  }
}

/** Unshipped agent PRs, releases and open deploys. */
function useDeliveryGroup(
  orgSlug: string,
  access: { deploys: boolean; projects: boolean },
) {
  const metrics = useDeploymentMetrics(orgSlug, access.deploys)
  // An empty slug keeps the query off for a user who cannot read deploys.
  const deploys = useRecentDeployments(access.deploys ? orgSlug : '', 50)
  const pending = usePendingDeploys(orgSlug, access.projects)
  const openPrs = useOpenPrCount(orgSlug, access.projects)
  const envName = useEnvironmentName(orgSlug)
  const summary: SummaryFigures = {}
  const group: Group = { items: [], note: '7 days', title: 'Delivery' }
  if (pending.data) {
    const total = pending.data.total ?? pending.data.data.length
    const oldest = pending.data.data[0]
    summary.unshipped = {
      oldestDays: oldest
        ? daysSince(oldest.merged_at, pending.dataUpdatedAt)
        : null,
      total,
    }
    group.items.push({
      label: 'Unshipped',
      to: '/deployments/waiting-to-ship',
      value: formatCount(total),
    })
  }
  if (openPrs != null) {
    group.items.push({
      label: 'Open PRs',
      // The filter of the Open PRs chip on Projects.
      to: '/projects?has_open_prs=1',
      value: formatCount(openPrs),
    })
  }
  if (metrics.data) {
    const envs = metrics.data.environments
    const total = envs.reduce((n, e) => n + e.total, 0)
    const top = envs[0]
    summary.releases = {
      top: top && { name: envName(top.slug), total: top.total },
      total,
    }
    group.items.push({ label: 'Releases', value: formatCount(total) })
  }
  if (deploys.data) {
    // ponytail: counts open deploys in the newest 50 only.
    const open = deploys.data.filter((d) => d.completed_at == null).length
    group.items.push({
      label: 'Deploying',
      to: '/deployments',
      value: formatCount(open),
    })
  }
  return { group, summary }
}

/**
 * The figures of the summary and the metric groups. Each query runs only
 * when the user can read it; a figure the user cannot read stays
 * undefined, and a group with no figures is left out.
 */
function useFigures(orgSlug: string) {
  const access = useOverviewAccess(orgSlug)
  const agents = useAgentsGroup(orgSlug, access.tickets)
  const delivery = useDeliveryGroup(orgSlug, access)
  const catalog = useCatalogGroup(orgSlug, access.platform)
  const health = useHealthSummary(orgSlug, access.projects)
  const summary: SummaryFigures = { ...agents.summary, ...delivery.summary }
  if (health) summary.health = health
  const groups = [agents.group, delivery.group, catalog].filter(
    (g) => g.items.length > 0,
  )
  return { access, groups, summary }
}

/** The teams whose score fell and rose most last month. */
function useHealthSummary(orgSlug: string, canRead: boolean) {
  const { month, monthly, rollup, teams } = useTeamHealth(orgSlug, canRead)
  if (!rollup.data || !monthly.data || !teams.data) return undefined
  const { fell, rose } = healthChanges(
    teamHealthRows(rollup.data, monthly.data, teams.data),
  )
  return { fell, month: MONTH_NAMES[month - 1], rose }
}

/**
 * Open PRs of the organization, drafts and archived projects left out:
 * the count of the Open PRs chip on Projects and the Deployments tab.
 */
function useOpenPrCount(orgSlug: string, canRead: boolean) {
  const { data } = useQuery({
    enabled: canRead,
    queryFn: ({ signal }) => getPullRequestCounts(orgSlug, signal),
    queryKey: ['pullRequestCounts', orgSlug],
  })
  return data?.projects.reduce((n, p) => n + p.open, 0)
}

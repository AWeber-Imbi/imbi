import { formatMoney } from '@/components/agents/agentDraft'
import { useAgentUsage } from '@/components/agents/agentQueries'
import { formatCount, sumTotals } from '@/components/agents/agentUsage'
import { StatCard } from '@/components/ui/stat-card'
import { useRecentDeployments } from '@/hooks/useRecentDeployments'

import { BusiestAgents } from './BusiestAgents'
import {
  buildSummary,
  daysSince,
  type HealthChange,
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
import { StackHealth } from './StackHealth'

const CATALOG = 'Catalog activity'

interface Group {
  items: { label: string; value: string }[]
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
          className="grid grid-cols-[repeat(auto-fit,minmax(340px,1fr))] gap-6"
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
      {access.projects && <StackHealth orgSlug={orgSlug} />}
    </section>
  )
}

/**
 * A titled group of figures: a 2-column grid of stat cards, or, for
 * Catalog activity, one card with a row per figure.
 */
function MetricGroup({ items, note, title }: Group) {
  return (
    <section aria-label={title} className="flex flex-col gap-2.5">
      <div className="flex items-baseline gap-2">
        <h2 className="m-0 text-sm font-semibold">{title}</h2>
        <span className="text-tertiary text-xs">{note}</span>
      </div>
      {title === CATALOG ? (
        <div className="border-tertiary bg-primary flex flex-1 flex-col justify-around divide-y rounded-lg border px-[18px] py-1.5">
          {items.map((i) => (
            <div
              className="flex items-baseline justify-between py-2.5"
              key={i.label}
            >
              <span className="text-overline text-tertiary uppercase">
                {i.label}
              </span>
              <span className="font-mono text-[22px] tabular-nums">
                {i.value}
              </span>
            </div>
          ))}
        </div>
      ) : (
        <div className="grid grid-cols-2 gap-3">
          {items.map((i) => (
            <StatCard key={i.label} {...i} />
          ))}
        </div>
      )}
    </section>
  )
}

/**
 * The figures of the summary and the metric groups. Each query runs only
 * when the user can read it; a figure the user cannot read stays
 * undefined, and a group with no figures is left out.
 */
function useFigures(orgSlug: string) {
  const access = useOverviewAccess(orgSlug)
  const tickets = useTicketFigures(orgSlug, access.tickets)
  const usage = useAgentUsage(orgSlug)
  const metrics = useDeploymentMetrics(orgSlug, access.deploys)
  // An empty slug keeps the query off for a user who cannot read deploys.
  const deploys = useRecentDeployments(access.deploys ? orgSlug : '', 50)
  const pending = usePendingDeploys(orgSlug, access.projects)
  const health = useTeamHealth(orgSlug, access.projects)
  const envName = useEnvironmentName(orgSlug)
  const activity = useActivityMetrics(orgSlug, access.platform)

  const summary: SummaryFigures = {}
  const agents: Group = { items: [], note: '30 days', title: 'Agents' }
  const delivery: Group = { items: [], note: '7 days', title: 'Delivery' }
  const catalog: Group = {
    items: [],
    note: '7 days · all organizations',
    title: CATALOG,
  }

  const running = tickets.running.data?.running
  const counts = tickets.all.data
  if (running != null && counts) {
    summary.running = running
    summary.waiting = counts.input
    agents.note = `30 days · ${formatCount(counts.queued)} queued`
    agents.items.push(
      { label: 'Running', value: formatCount(running) },
      { label: 'Waiting on people', value: formatCount(counts.input) },
    )
  }
  if (usage.data) {
    const runs = sumTotals(usage.data.agents).tasks
    summary.runs = runs
    const mtd = Object.values(usage.data.month_to_date).reduce(
      (n, v) => n + Number(v),
      0,
    )
    agents.items.push(
      { label: 'Runs', value: formatCount(runs) },
      { label: 'Spend MTD', value: formatMoney(mtd) },
    )
  }
  const agentPrs = pending.data
  if (agentPrs) {
    const total = agentPrs.total ?? agentPrs.data.length
    const oldest = agentPrs.data[0]
    const oldestDays = oldest
      ? daysSince(oldest.merged_at, pending.dataUpdatedAt)
      : null
    summary.unshipped = { oldestDays, total }
    delivery.items.push({ label: 'Unshipped', value: formatCount(total) })
  }
  if (metrics.data) {
    const envs = metrics.data.environments
    const total = envs.reduce((n, e) => n + e.total, 0)
    const top = envs[0]
    summary.releases = {
      top: top && { name: envName(top.slug), total: top.total },
      total,
    }
    delivery.items.push({ label: 'Releases', value: formatCount(total) })
  }
  if (deploys.data) {
    // ponytail: counts open deploys in the newest 50 only.
    const open = deploys.data.filter((d) => d.completed_at == null).length
    delivery.items.push({ label: 'Deploying', value: formatCount(open) })
  }
  if (activity.data) {
    // Deployments are the Releases figure above, from the same rows.
    catalog.items.push(
      {
        label: 'New versions',
        value: formatCount(activity.data.releases.total),
      },
      { label: 'Events', value: formatCount(activity.data.events.total) },
      {
        label: 'Ops log entries',
        value: formatCount(activity.data.ops_log.total),
      },
      {
        label: 'Pull requests',
        value: formatCount(activity.data.pull_requests.total),
      },
    )
  }
  if (health.rollup.data && health.monthly.data && health.teams.data) {
    let fell: HealthChange | undefined
    let rose: HealthChange | undefined
    for (const r of teamHealthRows(
      health.rollup.data,
      health.monthly.data,
      health.teams.data,
    )) {
      if (r.cur == null || r.prev == null) continue
      const points = r.cur - r.prev
      if (points < 0 && points < (fell?.points ?? 0))
        fell = { points, team: r.name }
      if (points > 0 && points > (rose?.points ?? 0))
        rose = { points, team: r.name }
    }
    summary.health = { fell, month: MONTH_NAMES[health.month - 1], rose }
  }
  const groups = [agents, delivery, catalog].filter((g) => g.items.length > 0)
  return { access, groups, summary }
}

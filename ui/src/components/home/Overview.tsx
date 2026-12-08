import { formatMoney } from '@/components/agents/agentDraft'
import { useAgentUsage } from '@/components/agents/agentQueries'
import {
  dailyValues,
  formatCount,
  sumTotals,
} from '@/components/agents/agentUsage'
import { formatElapsed } from '@/components/agents/taskEvents'

import { BusiestAgents } from './BusiestAgents'
import { Deploying } from './Deploying'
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
  useWaitingTickets,
} from './queries'
import { RecentRuns } from './RecentRuns'
import { ReleasesByEnvironment } from './ReleasesByEnvironment'
import { Resources } from './Resources'
import { StackHealth } from './StackHealth'
import { Sparkline } from './ui'
import { UnshippedMerges } from './UnshippedMerges'
import { WaitingOnPeople } from './WaitingOnPeople'

interface TileProps {
  label: string
  note?: string
  spark?: number[]
  sparkLabel?: string
  value: string
}

/** Home › Overview: the organization at a glance. */
export function Overview({ orgSlug }: { orgSlug: string }) {
  const { access, summary, tiles } = useFigures(orgSlug)
  const text = buildSummary(summary)
  return (
    <section aria-label="Overview" className="flex flex-col gap-4">
      {text && (
        <p className="text-secondary m-0 max-w-260 text-base leading-relaxed">
          {text}
        </p>
      )}
      {tiles.length > 0 && (
        <div className="grid grid-cols-[repeat(auto-fit,minmax(160px,1fr))] gap-3">
          {tiles.map((t) => (
            <Tile key={t.label} {...t} />
          ))}
        </div>
      )}
      {access.projects && <StackHealth orgSlug={orgSlug} />}
      <div className="grid grid-cols-[repeat(auto-fit,minmax(360px,1fr))] items-stretch gap-4">
        {access.tickets && <BusiestAgents orgSlug={orgSlug} />}
        {access.deploys && <ReleasesByEnvironment orgSlug={orgSlug} />}
        {access.projects && <UnshippedMerges orgSlug={orgSlug} />}
      </div>
      <div className="grid grid-cols-1 items-start gap-4 lg:grid-cols-[minmax(0,2fr)_minmax(300px,1fr)]">
        {access.tickets && <RecentRuns orgSlug={orgSlug} />}
        <div className="flex flex-col gap-4">
          {access.projects && <ProjectHealth orgSlug={orgSlug} />}
          {access.tickets && <WaitingOnPeople orgSlug={orgSlug} />}
          {access.deploys && <Deploying orgSlug={orgSlug} />}
          <Resources />
        </div>
      </div>
    </section>
  )
}

function Tile({ label, note, spark, sparkLabel, value }: TileProps) {
  return (
    <div className="border-border bg-card flex min-w-0 flex-col gap-0.5 rounded-lg border px-4 py-3.5">
      <p className="text-overline text-tertiary font-medium uppercase">
        {label}
      </p>
      <div className="text-[28px] leading-tight font-medium tabular-nums">
        {value}
      </div>
      {spark && (
        <Sparkline
          height={22}
          label={sparkLabel ?? label}
          values={spark}
          width={128}
        />
      )}
      {note && (
        <span className="text-tertiary text-[12.5px] tabular-nums">{note}</span>
      )}
    </div>
  )
}

/**
 * The figures of the summary and the tiles. Each query runs only when
 * the user can read it; a figure the user cannot read stays undefined.
 */
function useFigures(orgSlug: string) {
  const access = useOverviewAccess(orgSlug)
  const tickets = useTicketFigures(orgSlug, access.tickets)
  const waiting = useWaitingTickets(orgSlug, access.tickets)
  const usage = useAgentUsage(orgSlug)
  const metrics = useDeploymentMetrics(orgSlug, access.deploys)
  const pending = usePendingDeploys(orgSlug, access.projects)
  const health = useTeamHealth(orgSlug, access.projects)
  const envName = useEnvironmentName(orgSlug)
  const activity = useActivityMetrics(orgSlug, access.platform)

  const summary: SummaryFigures = {}
  const tiles: TileProps[] = []

  const running = tickets.running.data?.running
  const counts = tickets.all.data
  if (running != null && counts) {
    summary.running = running
    summary.waiting = counts.input
    const oldest = waiting.data?.[0]
    tiles.push(
      {
        label: 'Agents running',
        note: `${formatCount(counts.queued)} queued`,
        value: formatCount(running),
      },
      {
        label: 'Waiting on people',
        note: oldest
          ? `oldest ${formatElapsed(
              waiting.dataUpdatedAt -
                Date.parse(oldest.blocked_since ?? oldest.updated_at),
            )}`
          : 'nobody waiting',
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
    tiles.push(
      {
        label: 'Agent runs',
        note: '30 days, daily',
        spark: dailyValues(usage.data, (r) => r.tasks),
        sparkLabel: 'Daily agent runs, 30 days',
        value: formatCount(runs),
      },
      {
        label: 'Agent spend',
        note: 'month to date',
        spark: dailyValues(usage.data, (r) => Number(r.cost)),
        sparkLabel: 'Daily agent spend, 30 days',
        value: formatMoney(mtd),
      },
    )
  }
  if (metrics.data) {
    const envs = metrics.data.environments
    const total = envs.reduce((n, e) => n + e.total, 0)
    const top = envs[0]
    summary.releases = {
      top: top && { name: envName(top.slug), total: top.total },
      total,
    }
    tiles.push({
      label: 'Releases',
      note: '7 days, daily',
      spark: metrics.data.days.map((_, i) =>
        envs.reduce((n, e) => n + (e.daily[i] ?? 0), 0),
      ),
      sparkLabel: 'Releases per day, 7 days',
      value: formatCount(total),
    })
  }
  if (activity.data) {
    // Deployments are the Releases tile above, from the same rows.
    const series = [
      ['New versions', activity.data.releases],
      ['Events', activity.data.events],
      ['Ops log entries', activity.data.ops_log],
      ['Pull requests', activity.data.pull_requests],
    ] as const
    for (const [label, s] of series) {
      tiles.push({
        label,
        note: '7 days, all your organizations',
        spark: s.daily,
        sparkLabel: `${label} per day, 7 days`,
        value: formatCount(s.total),
      })
    }
  }
  const agentPrs = pending.agents.data
  if (agentPrs) {
    const total = agentPrs.total ?? agentPrs.data.length
    const oldest = agentPrs.data[0]
    const oldestDays = oldest
      ? daysSince(oldest.merged_at, pending.agents.dataUpdatedAt)
      : null
    summary.unshipped = { oldestDays, total }
    tiles.push({
      label: 'Unshipped merges',
      note:
        oldestDays == null
          ? 'agent PRs'
          : `agent PRs, oldest ${oldestDays} days`,
      value: formatCount(total),
    })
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
  return { access, summary, tiles }
}

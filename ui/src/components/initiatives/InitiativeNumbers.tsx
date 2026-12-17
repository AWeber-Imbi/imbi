import { useQuery } from '@tanstack/react-query'

import { getInitiativeNumbers } from '@/api/endpoints'
import { formatMoney } from '@/components/agents/agentDraft'
import { ticketsPath } from '@/components/agents/agentsNav'
import { daysBetween, formatShare } from '@/components/agents/agentUsage'
import { formatElapsed } from '@/components/agents/taskEvents'
import { UsageBars } from '@/components/agents/UsageBars'
import { AdminTable } from '@/components/ui/admin-table'
import { Card } from '@/components/ui/card'
import { ErrorBanner } from '@/components/ui/error-banner'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Sk } from '@/components/ui/skeleton'
import { StatCard } from '@/components/ui/stat-card'
import { useUrlParam } from '@/hooks/useUrlParam'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import type { Initiative, InitiativeNumbers as Numbers } from '@/types'

import { labelOf } from './initiativeData'
import { Num } from './parts'

const PERIODS = [7, 30, 90]

const COLORS = ['var(--ds-action-bg)', 'var(--color-entity-project)']

type Pool = Numbers['pools'][number]

/** The share, the finished tickets, the cost, and the time in stage. */
export function InitiativeNumbers({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const [periodParam, setPeriod] = useUrlParam(
    'days',
    '30',
    PERIODS.map(String),
  )
  const period = Number(periodParam)
  const { data, error } = useQuery({
    queryFn: ({ signal }) =>
      getInitiativeNumbers(orgSlug, initiative.key, period, signal),
    queryKey: queryKeys.initiatives(
      orgSlug,
      initiative.key,
      'numbers',
      String(period),
    ),
  })
  if (error && !data)
    return <ErrorBanner error={error} title="Failed to load numbers" />
  const days = data ? daysBetween(data.start, data.end) : []
  const daily = <T extends { day: string }>(
    rows: T[],
    of: (row: T) => number,
  ) =>
    days.map((day) => {
      const row = rows.find((r) => r.day === day)
      return row ? of(row) : 0
    })
  const sum = (key: 'agents' | 'people') =>
    (data?.done ?? []).reduce((n, d) => n + d[key], 0)
  const stat = (value: number) => (data ? String(value) : '')
  return (
    <div className="flex flex-col gap-6">
      <SegmentedControl
        ariaLabel="Period"
        className="self-start"
        onValueChange={setPeriod}
        value={periodParam}
      >
        {PERIODS.map((n) => (
          <SegmentedControlItem key={n} value={String(n)}>
            {n} days
          </SegmentedControlItem>
        ))}
      </SegmentedControl>
      <div className="grid gap-4 sm:grid-cols-3">
        <StatCard
          label="Agent cost, all time"
          value={formatMoney(initiative.cost_total)}
        />
        <StatCard
          label="Done by agents"
          loading={!data}
          value={stat(sum('agents'))}
        />
        <StatCard
          label="Done by people"
          loading={!data}
          value={stat(sum('people'))}
        />
      </div>
      {!data ? (
        <div aria-busy>
          <Sk h={240} />
        </div>
      ) : (
        <>
          {data.pools.map((pool) => (
            <Chart
              days={days}
              empty="No starts in this period."
              key={pool.team?.id ?? pool.kind}
              note={shareNote(pool)}
              series={[
                {
                  label: 'This initiative',
                  values: daily(pool.by_day, (d) => d.starts),
                },
                {
                  label: 'Other work',
                  values: daily(pool.by_day, (d) => d.total - d.starts),
                },
              ]}
              title={`Starts per day, ${poolName(pool)}`}
            />
          ))}
          <Chart
            days={days}
            empty="No ticket closed as done in this period."
            series={[
              { label: 'Agents', values: daily(data.done, (d) => d.agents) },
              { label: 'People', values: daily(data.done, (d) => d.people) },
            ]}
            title="Tickets done per day"
          />
          <div className="grid items-start gap-6 lg:grid-cols-2">
            <AdminTable
              columns={[
                {
                  header: 'Ticket',
                  key: 'ticket',
                  render: (t) => (
                    <span>
                      <span className="text-tertiary mr-2 font-mono text-xs">
                        {t.short_id}
                      </span>
                      {t.title}
                    </span>
                  ),
                },
                {
                  cellAlign: 'right',
                  header: 'Cost',
                  headerAlign: 'right',
                  key: 'cost',
                  render: (t) => <Num>{formatMoney(t.cost_total)}</Num>,
                },
              ]}
              emptyMessage={
                data.costs
                  ? 'No agent cost yet.'
                  : 'You need ticket:read to see the tickets.'
              }
              getRowHref={(t) => ticketsPath(orgSlug, t.short_id)}
              getRowKey={(t) => t.short_id}
              getRowLabel={(t) => t.title}
              rows={data.costs ?? []}
            />
            <AdminTable
              columns={[
                {
                  header: 'Stage',
                  key: 'stage',
                  render: (s) => labelOf(s.stage),
                },
                {
                  cellAlign: 'right',
                  header: 'Tickets',
                  headerAlign: 'right',
                  key: 'tickets',
                  render: (s) => <Num>{s.tickets}</Num>,
                },
                {
                  cellAlign: 'right',
                  header: 'Average time',
                  headerAlign: 'right',
                  key: 'hours',
                  render: (s) => (
                    <Num>{formatElapsed(s.hours * 3_600_000)}</Num>
                  ),
                },
              ]}
              emptyMessage={
                data.stages
                  ? 'No ticket has a stage.'
                  : 'The ticket log did not answer.'
              }
              getRowKey={(s) => s.stage}
              rows={data.stages ?? []}
            />
          </div>
        </>
      )}
    </div>
  )
}

/** Stacked bars for each day: the first series is at the bottom. */
function Chart({
  days,
  empty,
  note,
  series,
  title,
}: {
  days: string[]
  empty: string
  note?: string
  series: { label: string; values: number[] }[]
  title: string
}) {
  const colored = series.map((s, i) => ({
    ...s,
    color: COLORS[i],
    key: s.label,
  }))
  const hasData = series.some((s) => s.values.some((n) => n > 0))
  return (
    <Card className="p-5">
      <div className="mb-4 flex flex-wrap items-center gap-x-5 gap-y-1">
        <h2 className="text-overline text-tertiary uppercase">{title}</h2>
        {note && <span className="text-secondary text-sm">{note}</span>}
        {hasData && (
          <span className="ml-auto flex gap-4">
            {colored.map(({ color, key }) => (
              <span
                className="text-secondary flex items-center gap-2 text-xs"
                key={key}
              >
                <span
                  className="size-2.25 rounded-xs"
                  style={{ background: color }}
                />
                {key}
              </span>
            ))}
          </span>
        )}
      </div>
      {hasData ? (
        <UsageBars
          days={days}
          format={wholeNumber}
          height={140}
          label={title}
          series={colored}
        />
      ) : (
        <p className="text-tertiary text-sm">{empty}</p>
      )}
    </Card>
  )
}

/** A count: the axis has no label between two whole numbers. */
const wholeNumber = (n: number) => (Number.isInteger(n) ? String(n) : '')

const poolName = (pool: Pool) =>
  pool.kind === 'agents' ? 'agents' : (pool.team?.name ?? 'people with no team')

const shareNote = (pool: Pool) =>
  [
    plural(pool.starts, { one: '# start', other: '# starts' }),
    pool.actual_share != null && `${formatShare(pool.actual_share)} of all`,
    pool.due_share != null && `${formatShare(pool.due_share)} due now`,
  ]
    .filter(Boolean)
    .join(' · ')

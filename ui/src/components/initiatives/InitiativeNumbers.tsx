import { type ReactNode, useState } from 'react'

import { useQuery } from '@tanstack/react-query'

import { getInitiativeNumbers } from '@/api/endpoints'
import { formatMoney } from '@/components/agents/agentDraft'
import { ticketsPath } from '@/components/agents/agentsNav'
import { daysBetween, formatShare } from '@/components/agents/agentUsage'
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
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import type { Initiative, InitiativeNumbers as Numbers } from '@/types'

import { labelOf } from './initiativeData'

const PERIODS = [7, 30, 90]

const MAIN = 'var(--ds-action-bg)'
const OTHER = 'var(--color-entity-project)'

type Pool = Numbers['pools'][number]

/** The share, the finished tickets, the cost, and the time in stage. */
export function InitiativeNumbers({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const [period, setPeriod] = useState(30)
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
  const days = lastDays(period)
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
        onValueChange={(v) => setPeriod(Number(v))}
        value={String(period)}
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
              empty="No starts in this period."
              key={pool.team?.id ?? pool.kind}
              legend={[
                ['This initiative', MAIN],
                ['Other work', OTHER],
              ]}
              note={shareNote(pool)}
              title={`Starts per day, ${poolName(pool)}`}
              total={pool.starts}
            >
              <UsageBars
                days={days}
                format={wholeNumber}
                height={140}
                label={`Starts per day, ${poolName(pool)}`}
                series={[
                  {
                    color: MAIN,
                    key: 'mine',
                    label: 'this initiative',
                    values: daily(pool.by_day, (d) => d.starts),
                  },
                  {
                    color: OTHER,
                    key: 'others',
                    label: 'other work',
                    values: daily(pool.by_day, (d) => d.total - d.starts),
                  },
                ]}
              />
            </Chart>
          ))}
          <Chart
            empty="No ticket closed as done in this period."
            legend={[
              ['Agents', MAIN],
              ['People', OTHER],
            ]}
            title="Tickets done per day"
            total={data.done.length}
          >
            <UsageBars
              days={days}
              format={wholeNumber}
              height={140}
              label="Tickets done per day"
              series={[
                {
                  color: MAIN,
                  key: 'agents',
                  label: 'agents',
                  values: daily(data.done, (d) => d.agents),
                },
                {
                  color: OTHER,
                  key: 'people',
                  label: 'people',
                  values: daily(data.done, (d) => d.people),
                },
              ]}
            />
          </Chart>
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
                  render: (t) => (
                    <span className="font-mono text-xs tabular-nums">
                      {formatMoney(t.cost_total)}
                    </span>
                  ),
                },
              ]}
              emptyMessage="No agent cost yet."
              getRowHref={(t) => ticketsPath(orgSlug, t.short_id)}
              getRowKey={(t) => t.short_id}
              getRowLabel={(t) => t.title}
              rows={data.costs}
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
                  render: (s) => (
                    <span className="font-mono text-xs tabular-nums">
                      {s.tickets}
                    </span>
                  ),
                },
                {
                  cellAlign: 'right',
                  header: 'Average time',
                  headerAlign: 'right',
                  key: 'hours',
                  render: (s) => (
                    <span className="font-mono text-xs tabular-nums">
                      {formatHours(s.hours)}
                    </span>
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

function Chart({
  children,
  empty,
  legend,
  note,
  title,
  total,
}: {
  children: ReactNode
  empty: string
  legend: [string, string][]
  note?: string
  title: string
  total: number
}) {
  return (
    <Card className="p-5">
      <div className="mb-4 flex flex-wrap items-center gap-x-5 gap-y-1">
        <h2 className="text-overline text-tertiary uppercase">{title}</h2>
        {note && <span className="text-secondary text-sm">{note}</span>}
        {total > 0 && (
          <span className="ml-auto flex gap-4">
            {legend.map(([name, color]) => (
              <span
                className="text-secondary flex items-center gap-2 text-xs"
                key={name}
              >
                <span
                  className="size-2.25 rounded-xs"
                  style={{ background: color }}
                />
                {name}
              </span>
            ))}
          </span>
        )}
      </div>
      {total > 0 ? children : <p className="text-tertiary text-sm">{empty}</p>}
    </Card>
  )
}

/** `45 min`, `3.5 h`, `2.1 days`. */
function formatHours(hours: number): string {
  if (hours < 1) return `${Math.round(hours * 60)} min`
  if (hours < 48) return `${+hours.toFixed(1)} h`
  return `${+(hours / 24).toFixed(1)} days`
}

/** The last `count` days in UTC, with today. */
function lastDays(count: number): string[] {
  const today = new Date()
  const first = new Date(today)
  first.setUTCDate(today.getUTCDate() - count + 1)
  const iso = (d: Date) => d.toISOString().slice(0, 10)
  return daysBetween(iso(first), iso(today))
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

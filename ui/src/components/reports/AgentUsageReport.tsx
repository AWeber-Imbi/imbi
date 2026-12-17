import { useState } from 'react'

import { formatMoney } from '@/components/agents/agentDraft'
import { useAgentList, useAgentUsage } from '@/components/agents/agentQueries'
import {
  agentNamer,
  cacheHit,
  capStatus,
  dailyValues,
  daysBetween,
  formatCount,
  formatShare,
  inputTokens,
  sumTotals,
} from '@/components/agents/agentUsage'
import { UsageBars } from '@/components/agents/UsageBars'
import { Alert } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Sk } from '@/components/ui/skeleton'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useUrlParam } from '@/hooks/useUrlParam'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { LABEL_SWATCHES } from '@/lib/chip-colors'
import { plural } from '@/lib/plural'
import type { Agent, AgentUsage, AgentUsageTotals } from '@/types'

const ALL = 'all'

type UsageRow = AgentUsage['agents'][number]
const RANGES = ['7', '30', '90']
const swatch = (name: string) =>
  LABEL_SWATCHES.find((s) => s.name === name)?.hex ?? ''
// The design's order: amber first, then Dusk, Clay, and Moss.
const SERIES_COLORS = [
  'var(--ds-action-bg)',
  swatch('Dusk'),
  swatch('Clay'),
  swatch('Moss'),
]
const OTHER_COLOR = 'var(--ds-text-tertiary)'
const OTHER = 'other'

type Column = 'agent' | 'cache' | 'cost' | 'tasks' | 'tokensIn' | 'tokensOut'

type Metric = 'cost' | 'tokens'

const COLUMNS: [Column, string][] = [
  ['agent', 'Agent'],
  ['tasks', 'Tickets'],
  ['tokensIn', 'Tokens in'],
  ['tokensOut', 'Tokens out'],
  ['cache', 'Cache hit'],
  ['cost', 'Cost'],
]

const metricOf: Record<Metric, (t: AgentUsageTotals) => number> = {
  cost: (t) => Number(t.cost),
  tokens: (t) => inputTokens(t) + t.tokens_out,
}

interface FocusProps {
  focus: null | string
  nameOf: (id: string) => string
  onFocus: (key: null | string) => void
  usage: AgentUsage
}

/** Token use and cost of the agents of the org, by day and by agent. */
export function AgentUsageReport() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const canRead = useHasPermission('ticket:read', orgSlug)
  const [, patch] = useUrlPatch()
  const [range, setRange] = useUrlParam('days', '30', RANGES)
  const [agentId, setAgentId] = useUrlParam('agent', ALL)
  const [metric, setMetric] = useUrlParam<Metric>('metric', 'cost', [
    'cost',
    'tokens',
  ])
  const [focus, setFocus] = useState<null | string>(null)
  const { data: agents = [], isSuccess: agentsLoaded } = useAgentList(orgSlug)
  const usage = useAgentUsage(orgSlug, {
    agent_id: agentId === ALL ? undefined : agentId,
    start: daysAgo(Number(range) - 1),
  })
  const nameOf = agentNamer(agents, agentsLoaded)

  if (!canRead) {
    return <Alert>You need the ticket:read permission to see usage.</Alert>
  }

  const reset = () => {
    patch({ agent: null, days: null })
    setFocus(null)
  }

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-2">
        <Select onValueChange={setRange} value={range}>
          <SelectTrigger aria-label="Range" className="h-8 w-auto text-xs">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {RANGES.map((r) => (
              <SelectItem key={r} value={r}>
                Last {r} days
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select
          onValueChange={(v) => {
            setAgentId(v)
            setFocus(null)
          }}
          value={agentId}
        >
          <SelectTrigger aria-label="Agent" className="h-8 w-auto text-xs">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>All agents</SelectItem>
            {agents.map((a) => (
              <SelectItem key={a.id} value={a.id}>
                {a.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Button
          className="text-action h-8 text-xs"
          onClick={reset}
          size="sm"
          variant="ghost"
        >
          Reset
        </Button>
      </div>

      {usage.error ? (
        <ErrorBanner error={usage.error} title="Failed to load usage" />
      ) : !usage.data ? (
        <UsageSkeleton />
      ) : (
        <>
          <CapWarnings agents={agents} usage={usage.data} />
          <UsageTotals usage={usage.data} />
          {usage.data.unpriced_reports > 0 && (
            <p className="text-tertiary text-xs">
              {plural(usage.data.unpriced_reports, {
                one: '# usage report had no price and counts as $0.',
                other: '# usage reports had no price and count as $0.',
              })}
            </p>
          )}
          <UsageChart
            focus={focus}
            metric={metric}
            nameOf={nameOf}
            onFocus={setFocus}
            onMetric={setMetric}
            usage={usage.data}
          />
          <UsageTable
            focus={focus}
            nameOf={nameOf}
            onFocus={setFocus}
            range={range}
            usage={usage.data}
          />
        </>
      )}
    </div>
  )
}

/** Agents at 80% or more of their advisory monthly cost cap. */
function CapWarnings({
  agents,
  usage,
}: {
  agents: Agent[]
  usage: AgentUsage
}) {
  const rows = agents.flatMap((a) => {
    const status = capStatus(a, Number(usage.month_to_date[a.id] ?? 0))
    return status ? [{ agent: a, status }] : []
  })
  if (rows.length === 0) return null
  const over = rows.some((r) => r.status.level === 'over')
  return (
    <Alert title="Monthly cost cap" variant={over ? 'danger' : 'warning'}>
      {rows.map(({ agent, status }) => (
        <p key={agent.id}>
          {agent.name} spent {formatMoney(status.spent)} of{' '}
          {formatMoney(status.cap)} this month ({formatShare(status.share)}
          ).
        </p>
      ))}
      <p className="mt-1 text-xs">
        The cap is advisory. Agents continue to run.
      </p>
    </Alert>
  )
}

/** The chart series: the top four agents by cost, then the rest. */
function chartSeries(agents: AgentUsageTotals[]) {
  const top = agents.length > 5 ? agents.slice(0, 4) : agents
  const series = top.map((a, i) => ({
    color: SERIES_COLORS[i],
    ids: [a.agent_id],
    key: a.agent_id,
  }))
  if (top.length < agents.length) {
    series.push({
      color: OTHER_COLOR,
      ids: agents.slice(4).map((a) => a.agent_id),
      key: OTHER,
    })
  }
  return series
}

/** The local date `n` days ago (YYYY-MM-DD). */
function daysAgo(n: number): string {
  const day = new Date()
  day.setDate(day.getDate() - n)
  return [day.getFullYear(), day.getMonth() + 1, day.getDate()]
    .map((part) => String(part).padStart(2, '0'))
    .join('-')
}

function UsageChart({
  focus,
  metric,
  nameOf,
  onFocus,
  onMetric,
  usage,
}: FocusProps & { metric: Metric; onMetric: (m: Metric) => void }) {
  const days = daysBetween(usage.start, usage.end)
  const all = chartSeries(usage.agents)
  const shown = all
    .filter((s) => !focus || s.key === focus)
    .map((s) => ({
      ...s,
      values: dailyValues(usage, metricOf[metric], new Set(s.ids)),
    }))
  const format =
    metric === 'cost'
      ? (n: number) => formatMoney(n)
      : (n: number) => formatCount(Math.round(n))
  const totals = days.map((_, i) => shown.reduce((n, s) => n + s.values[i], 0))
  const label = (key: string) => (key === OTHER ? 'Other agents' : nameOf(key))

  return (
    <div className="border-border bg-card rounded-lg border">
      <div className="border-border flex items-end justify-between border-b px-5 py-4">
        <SegmentedControl
          ariaLabel="Chart metric"
          onValueChange={(v) => onMetric(v as Metric)}
          value={metric}
        >
          <SegmentedControlItem value="cost">Cost</SegmentedControlItem>
          <SegmentedControlItem value="tokens">
            Token usage
          </SegmentedControlItem>
        </SegmentedControl>
        <span className="text-tertiary flex items-center gap-4 font-mono text-xs tabular-nums">
          <span>
            by agent · {metric === 'cost' ? 'dollars' : 'tokens'} per day
          </span>
          <span>peak {format(Math.max(0, ...totals))}</span>
        </span>
      </div>
      {usage.agents.length === 0 ? (
        <p className="text-tertiary px-5 py-10 text-center text-sm">
          No usage in this range.
        </p>
      ) : (
        <>
          <div className="px-5 pt-5">
            <UsageBars
              days={days}
              format={format}
              label={`${metric === 'cost' ? 'Cost' : 'Tokens'} per day by agent`}
              series={shown}
            />
          </div>
          <div className="flex flex-wrap gap-x-5 gap-y-2 px-5 py-4">
            {all.map((s) => (
              <Button
                aria-pressed={focus === s.key}
                className={`h-auto gap-2 p-0 text-xs font-normal hover:bg-transparent ${!focus || focus === s.key ? 'text-secondary' : 'text-tertiary opacity-40'}`}
                key={s.key}
                onClick={() => onFocus(focus === s.key ? null : s.key)}
                variant="ghost"
              >
                <span
                  className="size-2.25 rounded-xs"
                  style={{ background: s.color }}
                />
                {label(s.key)}
              </Button>
            ))}
            {focus && (
              <span className="text-tertiary ml-auto text-xs">
                Showing {label(focus)} only. Click again to show all.
              </span>
            )}
          </div>
        </>
      )}
    </div>
  )
}

/** The report while usage loads: tiles, chart and table at their size. */
function UsageSkeleton() {
  return (
    <div aria-busy="true" className="flex flex-col gap-4">
      <div className="grid grid-cols-3 gap-4">
        {[0, 1, 2].map((i) => (
          <div
            className="border-border bg-card flex flex-col gap-2 rounded-lg border px-5 py-4"
            key={i}
          >
            <Sk h={12} w={70} />
            <Sk h={28} w={120} />
            <Sk h={12} w={110} />
          </div>
        ))}
      </div>
      <div className="border-border bg-card rounded-lg border">
        <div className="border-border flex items-end justify-between border-b px-5 py-4">
          <Sk h={32} r={6} w={190} />
          <Sk h={12} w={200} />
        </div>
        <div className="px-5 pt-5 pb-4">
          <Sk h={200} r={4} w="100%" />
          <Sk className="mt-6" h={12} w="50%" />
        </div>
      </div>
      <div className="border-border bg-card rounded-lg border">
        <div className="border-border flex items-center justify-between border-b px-5 py-4">
          <Sk h={18} w={130} />
          <Sk h={12} w={160} />
        </div>
        {[0, 1, 2, 3].map((i) => (
          <div
            className="border-border flex items-center justify-between border-b px-5 py-3 last:border-0"
            key={i}
          >
            <Sk h={14} w={140} />
            <Sk h={14} w="45%" />
          </div>
        ))}
      </div>
    </div>
  )
}

function UsageTable({
  focus,
  nameOf,
  onFocus,
  range,
  usage,
}: FocusProps & { range: string }) {
  const series = chartSeries(usage.agents)
  const colorOf = (id: string) =>
    series.find((s) => s.ids.includes(id))?.color ?? OTHER_COLOR
  const keyOf = (id: string) => series.find((s) => s.ids.includes(id))?.key
  const total = sumTotals(usage.agents)
  const cell = 'px-5 py-2.5 text-right font-mono text-sm tabular-nums'
  const head = 'text-overline text-tertiary h-auto px-5 py-2.5 uppercase'
  // ponytail: accessors close over nameOf (new each render), so the sort
  // reruns every render; fine for a per-agent table.
  const accessors = {
    agent: (r: UsageRow) => nameOf(r.agent_id),
    cache: (r: UsageRow) => cacheHit(r),
    cost: (r: UsageRow) => Number(r.cost),
    tasks: (r: UsageRow) => r.tasks,
    tokensIn: (r: UsageRow) => inputTokens(r),
    tokensOut: (r: UsageRow) => r.tokens_out,
  }
  const { sorted, ...sort } = useSort(usage.agents, accessors)

  return (
    <div className="border-border bg-card overflow-hidden rounded-lg border">
      <div className="border-border flex items-center justify-between border-b px-5 py-4">
        <h3 className="text-card-title">Usage by agent</h3>
        <span className="text-tertiary text-xs">
          Grouped by agent · last {range} days
        </span>
      </div>
      <Table>
        <TableHeader>
          <TableRow className="hover:bg-transparent">
            {COLUMNS.map(([key, text]) => (
              <TableHead
                aria-sort={sort.ariaSort(key)}
                className={`${head} ${key === 'agent' ? 'text-left' : 'text-right'}`}
                key={key}
              >
                <SortButton column={key} sort={sort}>
                  {text}
                </SortButton>
              </TableHead>
            ))}
          </TableRow>
        </TableHeader>
        <TableBody>
          {sorted.map((row) => {
            const key = keyOf(row.agent_id) ?? row.agent_id
            return (
              <TableRow
                className={`cursor-pointer ${focus && focus !== key ? 'opacity-45' : ''} ${focus === key ? 'bg-secondary' : ''}`}
                key={row.agent_id}
                onClick={() => onFocus(focus === key ? null : key)}
              >
                <TableCell className="px-5 py-2.5">
                  <span className="flex items-center gap-2">
                    <span
                      className="size-2.25 rounded-xs"
                      style={{ background: colorOf(row.agent_id) }}
                    />
                    <span className="text-sm font-medium">
                      {nameOf(row.agent_id)}
                    </span>
                  </span>
                </TableCell>
                <TableCell className={cell}>{formatCount(row.tasks)}</TableCell>
                <TableCell className={cell}>
                  {formatCount(inputTokens(row))}
                </TableCell>
                <TableCell className={cell}>
                  {formatCount(row.tokens_out)}
                </TableCell>
                <TableCell className={`${cell} text-secondary`}>
                  {formatShare(cacheHit(row))}
                </TableCell>
                <TableCell className={cell}>{formatMoney(row.cost)}</TableCell>
              </TableRow>
            )
          })}
          <TableRow className="bg-secondary hover:bg-secondary">
            <TableCell className="px-5 py-2.5 text-sm font-semibold">
              Total
            </TableCell>
            <TableCell className={`${cell} font-semibold`}>
              {formatCount(total.tasks)}
            </TableCell>
            <TableCell className={`${cell} font-semibold`}>
              {formatCount(inputTokens(total))}
            </TableCell>
            <TableCell className={`${cell} font-semibold`}>
              {formatCount(total.tokens_out)}
            </TableCell>
            <TableCell className={`${cell} text-secondary`}>
              {formatShare(cacheHit(total))}
            </TableCell>
            <TableCell className={`${cell} font-semibold`}>
              {formatMoney(total.cost)}
            </TableCell>
          </TableRow>
        </TableBody>
      </Table>
    </div>
  )
}

function UsageTotals({ usage }: { usage: AgentUsage }) {
  const total = sumTotals(usage.agents)
  const tiles = [
    {
      label: 'Tokens in',
      note: 'includes cached reads',
      value: formatCount(inputTokens(total)),
    },
    {
      label: 'Tokens out',
      note: 'billed at the output rate',
      value: formatCount(total.tokens_out),
    },
    {
      label: 'Spend',
      note: plural(total.tasks, { one: '# task', other: '# tasks' }),
      value: formatMoney(total.cost),
    },
  ]
  return (
    <div className="grid grid-cols-3 gap-4">
      {tiles.map((t) => (
        <div
          className="border-border bg-card flex flex-col gap-1 rounded-lg border px-5 py-4"
          key={t.label}
        >
          <span className="text-secondary text-xs">{t.label}</span>
          <span className="font-mono text-2xl tracking-tight tabular-nums">
            {t.value}
          </span>
          <span className="text-tertiary text-xs">{t.note}</span>
        </div>
      ))}
    </div>
  )
}

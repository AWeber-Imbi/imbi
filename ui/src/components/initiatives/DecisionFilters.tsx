import { useState } from 'react'

import { format, parseISO, subDays } from 'date-fns'

import { DatePicker } from '@/components/ui/date-picker'
import { FilterPopover } from '@/components/ui/filter-popover'
import { Input } from '@/components/ui/input'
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
import { useUrlSearch } from '@/hooks/useUrlParam'
import type { UrlPatch } from '@/hooks/useUrlPatch'
import { toDateOnlyIso } from '@/lib/formatDate'
import { plural } from '@/lib/plural'
import { toggled } from '@/lib/utils'
import type { ProposalCounts, ProposalFilters } from '@/types'

import { labelOf } from './initiativeData'
import type { Outcome } from './proposalParts'

type Kind = NonNullable<ProposalFilters['action']>[number]

// A record, so a new kind of the API is a type error here.
const KINDS: Record<Kind, true> = {
  answer_request: true,
  ask_person: true,
  change_ticket: true,
  close_ticket: true,
  create_analysis_ticket: true,
  create_ticket: true,
  move_ticket: true,
  rank_ticket: true,
  recommend_level: true,
  state_conflict: true,
}

const CHART_DAYS = 90

const RANGES = [7, 30, 90] as const

/** The day `n - 1` days ago: the first day of the last `n` days. */
const firstOf = (n: number) => toDateOnlyIso(subDays(new Date(), n - 1))

const SERIES: { className: string; label: string; of: readonly Outcome[] }[] = [
  {
    className: 'bg-(--ds-text-info)',
    label: 'Rejected by a person',
    of: ['rejected'],
  },
  {
    className: 'bg-(--ds-text-danger)',
    label: 'Refused or failed',
    of: ['refused', 'failed'],
  },
  {
    className: 'bg-(--ds-text-secondary)',
    label: 'Applied or waiting',
    of: ['pending', 'applying', 'applied', 'partly_applied', 'recommended'],
  },
]

/** The search, the filters, the range of days and the chart above the
 * decision log. All of them live in the URL. */
export function DecisionFilters({
  counts,
  onPatch,
  params,
}: {
  counts?: ProposalCounts
  onPatch: (changes: UrlPatch) => void
  params: URLSearchParams
}) {
  const [search, setSearch] = useUrlSearch()
  const actions = new Set(params.getAll('action'))
  const from = params.get('from') ?? ''
  const to = params.get('to') ?? ''
  const today = toDateOnlyIso(new Date())
  const range = RANGES.find((n) => from === firstOf(n) && (!to || to === today))
  return (
    <section aria-label="Find decisions" className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <Input
          aria-label="Search decisions"
          className="max-w-sm flex-1"
          maxLength={200}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search title, project, ticket or reason"
          type="search"
          value={search}
        />
        <FilterPopover
          activeFilters={actions}
          label="Action"
          onClear={() => onPatch({ action: null })}
          onToggle={(kind) => onPatch({ action: toggled(actions, kind) })}
          options={Object.keys(KINDS).map((k) => ({
            label: labelOf(k),
            slug: k,
          }))}
          variant="button"
        />
        <Select
          onValueChange={(v) => onPatch({ by: v === 'anyone' ? null : v })}
          value={params.get('by') ?? 'anyone'}
        >
          <SelectTrigger aria-label="Decided by" className="w-56">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="anyone">Decided by anyone</SelectItem>
            <SelectItem value="auto">Applied automatically</SelectItem>
            {counts?.deciders.map((email) => (
              <SelectItem key={email} value={email}>
                {email}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <DatePicker
          aria-label="From date"
          onChange={(v) => onPatch({ from: v })}
          value={from}
        />
        <span className="text-tertiary text-sm">to</span>
        <DatePicker
          aria-label="To date"
          onChange={(v) => onPatch({ to: v })}
          value={to}
        />
        <SegmentedControl
          ariaLabel="Date range"
          onValueChange={(v) => onPatch({ from: firstOf(Number(v)), to: null })}
          value={range ? String(range) : ''}
        >
          {RANGES.map((n) => (
            <SegmentedControlItem key={n} value={String(n)}>
              {n} days
            </SegmentedControlItem>
          ))}
        </SegmentedControl>
      </div>
      <Chart
        days={counts?.days ?? []}
        from={from}
        onRange={(a, b) => onPatch({ from: a, to: b })}
        to={to}
      />
    </section>
  )
}

/** The decisions of each of the last 90 days. A drag sets the range. */
function Chart({
  days,
  from,
  onRange,
  to,
}: {
  days: ProposalCounts['days']
  from: string
  onRange: (from: string, to: string) => void
  to: string
}) {
  const [drag, setDrag] = useState<[string, string] | null>(null)
  const bars = Array.from({ length: CHART_DAYS }, (_, i) => {
    const day = firstOf(CHART_DAYS - i)
    const found = days.filter((d) => d.day === day)
    const counts = SERIES.map((s) =>
      found
        .filter((d) => s.of.includes(d.outcome))
        .reduce((sum, d) => sum + d.count, 0),
    )
    return { counts, day, total: counts.reduce((a, b) => a + b, 0) }
  })
  const max = Math.max(4, ...bars.map((b) => b.total))
  const [start, end] = drag ? [...drag].sort() : [from, to]
  const finish = () => {
    if (!drag) return
    const [a, b] = [...drag].sort()
    setDrag(null)
    onRange(a, b)
  }
  const label = (day: string) => format(parseISO(day), 'MMM d')
  return (
    <div className="border-tertiary flex flex-col gap-2 rounded-lg border p-3">
      <div className="text-secondary flex flex-wrap items-center gap-4 text-xs">
        <span className="text-primary text-sm font-medium">
          Decisions per day
        </span>
        {[...SERIES].reverse().map((s) => (
          <span className="flex items-center gap-1.5" key={s.label}>
            <span className={`size-2 rounded-xs ${s.className}`} />
            {s.label}
          </span>
        ))}
      </div>
      {/* The pointer only: the date fields are the keyboard way. */}
      <div
        aria-hidden
        className="flex h-14 gap-0.5 select-none"
        onMouseLeave={finish}
        onMouseUp={finish}
      >
        {bars.map((bar) => (
          <div
            className={`hover:bg-secondary flex min-w-0 flex-1 cursor-crosshair flex-col justify-end gap-px ${
              (start && bar.day < start) || (end && bar.day > end)
                ? 'opacity-30'
                : ''
            }`}
            key={bar.day}
            onMouseDown={() => setDrag([bar.day, bar.day])}
            onMouseEnter={() => drag && setDrag([drag[0], bar.day])}
            title={`${label(bar.day)}: ${plural(bar.total, { one: '# decision', other: '# decisions' })}`}
          >
            {bar.counts.map((n, i) => (
              <span
                className={SERIES[i].className}
                key={SERIES[i].label}
                style={{ height: `${(100 * n) / max}%` }}
              />
            ))}
          </div>
        ))}
      </div>
      <div className="text-tertiary flex justify-between text-xs">
        <span>{label(bars[0].day)}</span>
        <span>Drag across days to set the range</span>
        <span>{label(bars[CHART_DAYS - 1].day)}</span>
      </div>
    </div>
  )
}

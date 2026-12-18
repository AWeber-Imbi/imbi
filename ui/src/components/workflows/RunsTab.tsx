import { type ReactNode, useMemo } from 'react'

import { Link } from 'react-router-dom'

import { Search } from 'lucide-react'

import { FilterSelect } from '@/components/admin/FilterSelect'
import { agentsPath, ticketsPath } from '@/components/agents/agentsNav'
import { AdminTable } from '@/components/ui/admin-table'
import { ErrorBanner } from '@/components/ui/error-banner'
import { FilterPopover } from '@/components/ui/filter-popover'
import { Input } from '@/components/ui/input'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { useTableFacets } from '@/components/ui/table-controls'
import { useDebouncedValue } from '@/hooks/useDebouncedValue'
import { useUrlParam, useUrlSearch } from '@/hooks/useUrlParam'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { formatCount } from '@/lib/formatCount'
import { plural } from '@/lib/plural'
import { cn } from '@/lib/utils'

import { RunStatusBadge } from './RunPanel'
import {
  durationMs,
  type FailureCause,
  failureCauses,
  formatDuration,
  isFailed,
  isOpen,
  originLabel,
} from './runs'
import type { OrgRun, OrgRunCount, WorkflowSummary } from './types'
import { useOrgRuns } from './workflowQueries'

type Segment = 'all' | 'failed' | 'open' | 'stuck' | 'succeeded'

const SEGMENTS: {
  label: string
  match: (r: Pick<OrgRun, 'status' | 'stuck'>) => boolean
  value: Segment
}[] = [
  { label: 'All', match: () => true, value: 'all' },
  { label: 'Failed', match: (r) => isFailed(r.status), value: 'failed' },
  { label: 'Stuck', match: (r) => r.stuck, value: 'stuck' },
  {
    label: 'Running',
    match: (r) => isOpen(r.status) && !r.stuck,
    value: 'open',
  },
  {
    label: 'Succeeded',
    match: (r) => r.status === 'succeeded',
    value: 'succeeded',
  },
]

const WINDOWS = [1, 7, 30]
const TRIGGERS: Record<string, string> = {
  human: 'Manual',
  schedule: 'Schedule',
  service_account: 'Service account',
  webhook: 'Webhook',
  workflow: 'Workflow',
}
const FACETS = ['trigger'] as const
const SORT = {
  duration: runMs,
  origin: originLabel,
  run: (r: OrgRun) => r.workflow_name,
  // A time, not text: the API gives some times without a fraction.
  started: (r: OrgRun) => Date.parse(r.created_at),
  step: (r: OrgRun) => r.failure?.title,
  task: (r: OrgRun) => r.failure?.task_id,
  why: (r: OrgRun) => r.reason,
}
type SortKey = keyof typeof SORT

/** A run that waited this long for an engine shows the wait. */
const QUEUED_NOTE_MS = 30_000

/** Workflows > Runs: the runs of every workflow, failures by cause. */
export function RunsTab({
  orgSlug,
  workflows,
}: {
  orgSlug: string
  workflows: WorkflowSummary[]
}) {
  const [params, patch] = useUrlPatch()
  const workflow = params.get('workflow') ?? ''
  const [daysParam, setDays] = useUrlParam('days', '7', WINDOWS.map(String))
  const days = Number(daysParam)
  const [search, setSearch] = useUrlSearch()
  const [segment, setSegment] = useUrlParam<Segment>(
    'status',
    'failed',
    SEGMENTS.map((s) => s.value),
  )
  const picked = params.get('cause')
  const setCause = (cause: null | string) => patch({ cause })
  const q = search.trim().toLowerCase()
  const debounced = useDebouncedValue(q, 300)
  const { counts: totals, runs } = useOrgRuns(
    orgSlug,
    days,
    workflow || undefined,
    debounced || undefined,
  )

  // The trigger filter also narrows the counts, so it takes both a run
  // and a count group.
  const { facet, matches } = useTableFacets<
    (typeof FACETS)[number],
    { origin_kind: string }
  >(FACETS, (r) => [r.origin_kind], runs.data ?? [])
  const base = useMemo(() => {
    return (runs.data ?? []).filter(
      (r) =>
        matches(r) &&
        (!q ||
          [
            r.id,
            r.workflow_name,
            r.origin_id,
            r.failure?.title,
            r.failure?.task_id,
            r.reason,
          ]
            .join(' ')
            .toLowerCase()
            .includes(q)),
    )
  }, [matches, q, runs.data])
  // The counts take every run (#769), also with a search (#1336).
  // Until they load for the current search, count the listed runs.
  const current = totals.data && debounced === q ? totals.data : null
  const groups = useMemo(
    () => (current ? current.filter(matches) : base.map(asCount)),
    [base, current, matches],
  )
  const causes = useMemo(() => failureCauses(groups), [groups])
  // A picked cause that the other filters left out filters nothing.
  const cause = causes.some((c) => c.reason === picked) ? picked : null
  const counts = useMemo(() => {
    const found: Partial<Record<Segment, number>> = {}
    for (const g of groups) {
      for (const s of SEGMENTS) {
        if (s.match(g)) found[s.value] = (found[s.value] ?? 0) + g.count
      }
    }
    return found
  }, [groups])
  const shown = useMemo(() => {
    const match = SEGMENTS.find((s) => s.value === segment)!.match
    return base.filter((r) => match(r) && (!cause || r.reason === cause))
  }, [base, cause, segment])
  const sort = useSort<OrgRun, SortKey>(shown, SORT, {
    dir: 'desc',
    key: 'started',
  })
  const header = (key: SortKey, label: string, filter?: ReactNode) =>
    sortHeader(sort, key, label, filter)

  const setWorkflow = (workflow: string) => patch({ workflow })

  if (runs.error) {
    return <ErrorBanner error={runs.error} title="Failed to load runs" />
  }
  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-wrap items-center gap-2.5">
        <div className="relative max-w-md min-w-64 flex-1">
          <Search className="text-tertiary absolute top-1/2 left-3 size-4 -translate-y-1/2" />
          <Input
            aria-label="Search runs"
            className="pl-10"
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search by run ID, workflow, step, task, or reason"
            value={search}
          />
        </div>
        <SegmentedControl
          ariaLabel="Run status"
          onValueChange={(v) => {
            setSegment(v as Segment)
            setCause(null)
          }}
          value={segment}
        >
          {SEGMENTS.map((s) => (
            <SegmentedControlItem key={s.value} value={s.value}>
              {s.label}
              {s.value !== 'all' && (
                <span className="text-tertiary">{counts[s.value] ?? 0}</span>
              )}
            </SegmentedControlItem>
          ))}
        </SegmentedControl>
        <FilterSelect
          any={false}
          label="Time window"
          onChange={setDays}
          options={WINDOWS.map((d) => [String(d), `Last ${windowLabel(d)}`])}
          value={daysParam}
        />
      </div>

      {totals.error && (
        <ErrorBanner
          message={
            totals.data
              ? 'The totals and the failure causes can be stale.'
              : 'The totals and the failure causes count only the listed runs, so they can be low.'
          }
          title="Failed to load run counts"
        />
      )}

      {causes.length > 0 && (segment === 'failed' || segment === 'all') && (
        <CauseTable causes={causes} onPick={setCause} selected={cause} />
      )}

      <section className="flex flex-col gap-2">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <div className="flex items-baseline gap-2.5">
            <h2 className="text-card-title">Runs</h2>
            <span className="text-secondary text-sm">
              {cause
                ? `${formatCount(shown.length)} failed with ${cause}`
                : `${formatCount(shown.length)} in the last ${windowLabel(days)}`}
            </span>
          </div>
        </div>
        <AdminTable
          columns={[
            {
              // The workflow filter is one workflow, sent to the API,
              // and kept in the URL for links from the definitions.
              ...header(
                'run',
                'Run',
                <FilterPopover
                  activeFilters={new Set(workflow ? [workflow] : [])}
                  label="Workflow"
                  onClear={() => setWorkflow('')}
                  onToggle={(slug) =>
                    setWorkflow(slug === workflow ? '' : slug)
                  }
                  options={workflows.map((w) => ({
                    label: w.name,
                    slug: w.slug,
                  }))}
                />,
              ),
              render: (r) => (
                <div className="flex min-w-0 flex-col gap-1">
                  <span className="flex items-center gap-2">
                    <RunStatusBadge status={r.status} />
                    <span className="text-secondary font-mono text-xs">
                      {r.id.slice(0, 8)}
                    </span>
                  </span>
                  <span className="truncate text-sm font-medium">
                    {r.workflow_name}
                  </span>
                </div>
              ),
            },
            {
              ...header(
                'origin',
                'Origin',
                // The list is capped, so it can lack a trigger that the
                // counts include: list every trigger.
                facet(
                  'trigger',
                  'Trigger',
                  (k) => TRIGGERS[k] ?? k,
                  Object.keys(TRIGGERS),
                ),
              ),
              render: (r) => (
                <span className="text-secondary text-sm">{originLabel(r)}</span>
              ),
            },
            {
              ...header('step', 'Failed step'),
              render: (r) =>
                r.failure ? (
                  <div className="flex flex-col">
                    <span className="text-sm">{r.failure.title}</span>
                    <span className="text-tertiary text-xs">
                      Attempt {r.failure.attempt}
                    </span>
                  </div>
                ) : (
                  <span className="text-tertiary text-sm">—</span>
                ),
            },
            {
              ...header('why', 'Why'),
              render: (r) => <Why run={r} />,
            },
            {
              ...header('task', 'Task'),
              interactive: true,
              render: (r) =>
                r.failure?.task_id ? (
                  <Link
                    className="text-secondary font-mono text-xs hover:underline"
                    to={ticketsPath(orgSlug, r.failure.task_id)}
                  >
                    {r.failure.task_id}
                  </Link>
                ) : (
                  <span className="text-tertiary text-sm">—</span>
                ),
            },
            {
              ...header('started', 'Started'),
              render: (r) => (
                <RelativeTime className="text-sm" value={r.created_at} />
              ),
            },
            {
              cellAlign: 'right',
              ...header('duration', 'Duration'),
              render: (r) => <RunDuration run={r} />,
            },
          ]}
          emptyMessage="No runs match."
          getRowHref={(r) =>
            agentsPath('workflows', r.workflow_slug, 'runs', r.id)
          }
          getRowKey={(r) => r.id}
          getRowLabel={(r) => `Run ${r.id.slice(0, 8)} of ${r.workflow_name}`}
          loading={runs.isLoading}
          rows={sort.sorted}
        />
      </section>
    </div>
  )
}

function CauseTable({
  causes,
  onPick,
  selected,
}: {
  causes: FailureCause[]
  onPick: (reason: null | string) => void
  selected: null | string
}) {
  const failed = causes.reduce((n, c) => n + c.count, 0)
  const most = causes[0].count
  const grid =
    'grid grid-cols-[minmax(0,2.4fr)_minmax(0,1.1fr)_minmax(0,2fr)_minmax(0,2.2fr)_90px] gap-4'
  return (
    <section className="border-tertiary bg-primary overflow-hidden rounded-lg border">
      <div className="border-tertiary flex flex-wrap items-baseline justify-between gap-2 border-b px-5 py-4">
        <div className="flex flex-wrap items-baseline gap-2.5">
          <h2 className="text-card-title">Failure causes</h2>
          <span className="text-secondary text-sm">
            {plural(failed, { one: '# failed run', other: '# failed runs' })},{' '}
            {plural(causes.length, { one: '# cause', other: '# causes' })}. The
            reason comes from the failed step.
          </span>
        </div>
        {selected && (
          <button
            className="text-action text-sm"
            onClick={() => onPick(null)}
            type="button"
          >
            Show all causes
          </button>
        )}
      </div>
      <div className="overflow-x-auto">
        <div className="min-w-225">
          <div
            className={cn(
              grid,
              'border-b border-tertiary px-5 py-2.5 text-overline text-tertiary uppercase',
            )}
          >
            <span>Reason</span>
            <span>Runs</span>
            <span>Workflow</span>
            <span>Failed step</span>
            <span>Last seen</span>
          </div>
          {causes.map((c) => (
            <button
              aria-pressed={selected === c.reason}
              className={cn(
                grid,
                'w-full items-center border-b border-tertiary px-5 py-3 text-left last:border-b-0 hover:bg-secondary',
                selected === c.reason && 'bg-tertiary',
              )}
              key={c.reason}
              onClick={() => onPick(selected === c.reason ? null : c.reason)}
              type="button"
            >
              <span className="flex min-w-0 flex-col">
                <span className="text-danger truncate font-mono text-sm">
                  {c.reason}
                </span>
                {c.outcome && (
                  <span className="text-tertiary text-xs">{c.outcome}</span>
                )}
              </span>
              <span className="flex items-center gap-2.5">
                <span className="w-6 text-right text-sm font-medium">
                  {formatCount(c.count)}
                </span>
                <span className="bg-tertiary h-1.5 flex-1 overflow-hidden rounded-sm">
                  <span
                    className="bg-danger block h-1.5"
                    style={{ width: `${(c.count / most) * 100}%` }}
                  />
                </span>
              </span>
              <span className="text-secondary text-sm">
                {c.workflows.join(', ')}
              </span>
              <span className="text-secondary text-sm">{c.steps}</span>
              <RelativeTime className="text-tertiary text-sm" value={c.last} />
            </button>
          ))}
        </div>
      </div>
    </section>
  )
}

function RunDuration({ run }: { run: OrgRun }) {
  const queued = durationMs(run.created_at, run.started_at)
  return (
    <div className="flex flex-col items-end">
      <span className="text-sm">{formatDuration(runMs(run))}</span>
      {queued !== null && queued >= QUEUED_NOTE_MS && (
        <span className="text-warning text-xs">
          queued {formatDuration(queued)}
        </span>
      )}
    </div>
  )
}

/** How long a run ran, or has run so far. */
function runMs(run: OrgRun) {
  return durationMs(run.started_at ?? run.created_at, run.closed_at)
}

function Why({ run }: { run: OrgRun }) {
  const reason = run.reason
  if (!reason) {
    return run.stuck ? (
      <span className="text-warning text-sm">No engine works on it</span>
    ) : (
      <span className="text-tertiary text-sm">—</span>
    )
  }
  return (
    <div className="flex max-w-90 flex-col gap-1">
      <span className="text-danger font-mono text-sm break-all">{reason}</span>
      {run.failure?.summary && (
        <span className="text-secondary line-clamp-2 text-xs">
          {run.failure.summary}
        </span>
      )}
    </div>
  )
}

const windowLabel = (days: number) =>
  plural(days, { one: '24 hours', other: '# days' })

/** A listed run as a count of one. */
function asCount(run: OrgRun): OrgRunCount {
  return {
    count: 1,
    last: run.created_at,
    origin_kind: run.origin_kind,
    outcome: run.failure?.outcome ?? null,
    reason: run.reason ?? null,
    status: run.status,
    stuck: run.stuck,
    title: run.failure?.title ?? null,
    workflow_name: run.workflow_name,
    workflow_slug: run.workflow_slug,
  }
}

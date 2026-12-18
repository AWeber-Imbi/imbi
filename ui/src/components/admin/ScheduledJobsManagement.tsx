import { type ReactNode, useEffect, useState } from 'react'

import {
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  listScheduledTaskRuns,
  listScheduledTasks,
  pauseScheduledTask,
  resumeScheduledTask,
} from '@/api/scheduler'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Sk } from '@/components/ui/skeleton'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { Switch } from '@/components/ui/switch'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAdminNav } from '@/hooks/useAdminNav'
import { useAuth } from '@/hooks/useAuth'
import { useUrlParam, useUrlSearch } from '@/hooks/useUrlParam'
import { extractApiErrorDetail } from '@/lib/apiError'
import { absTime } from '@/lib/formatDate'
import type { ScheduledRun, ScheduledTask } from '@/types/scheduler'

import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import { DayChips } from './scheduled-jobs/DayChips'
import { ScheduledJobDetail } from './scheduled-jobs/ScheduledJobDetail'
import { ScheduledJobForm } from './scheduled-jobs/ScheduledJobForm'
import {
  isFailing,
  jobDisplayState,
  jobKey,
  nextRunLabel,
  ownOrg,
  parseJobKey,
  STATE_LABELS,
  targetSummary,
  taskPermissions,
  triggerDays,
  triggerSummary,
} from './scheduled-jobs/scheduledJobs'
import { RecentRuns, StatePill } from './scheduled-jobs/StatePill'

type Filter = 'all' | 'failing' | 'paused' | 'system'

const FILTERS: [Filter, string][] = [
  ['all', 'All'],
  ['system', 'System'],
  ['failing', 'Last run failed'],
  ['paused', 'Paused'],
]

const RECENT_RUNS = 8
const MINUTE_MS = 60_000

type SortKey = 'calls' | 'enabled' | 'job' | 'last' | 'next'

// The time now, ticking each minute so "in 3h" stays true on an open page.
function useMinuteClock(): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), MINUTE_MS)
    return () => clearInterval(timer)
  }, [])
  return now
}

const FACET_KEYS = ['calls', 'enabled', 'kind', 'last', 'schedule'] as const
type FacetKey = (typeof FACET_KEYS)[number]

const FACET_LABELS: Record<string, string> = {
  disabled: 'Off',
  enabled: 'On',
  gateway: 'Gateway',
  system: 'System',
  user: 'Custom',
  ...STATE_LABELS,
}

// The columns the user can hide; Job always shows.
const OPTIONAL_COLUMNS: [string, string][] = [
  ['schedule', 'Schedule'],
  ['calls', 'Calls'],
  ['next', 'Next run'],
  ['last', 'Last run'],
  ['recent', 'Recent'],
  ['enabled', 'On'],
]

// Automate › Schedules. The scheduler calls these tasks; the
// UI says "jobs" so they are not confused with tickets.
export function ScheduledJobsManagement() {
  const { slug: key, viewMode } = useAdminNav('/schedules')
  const { isLoading, selectedOrganization } = useOrganization()
  if (viewMode === 'create') return <ScheduledJobForm job={null} />
  if (!key || viewMode === 'list') return <ScheduledJobsList />
  const { org, slug } = parseJobKey(key)
  // An old link has no organization: use the selected one.
  const orgSlug = org ?? selectedOrganization?.slug
  if (orgSlug === undefined) {
    return isLoading ? <Sk h={160} w="100%" /> : <ScheduledJobsList />
  }
  return viewMode === 'edit' ? (
    <ScheduledJobForm job={{ orgSlug, slug }} />
  ) : (
    <ScheduledJobDetail orgSlug={orgSlug} slug={slug} />
  )
}

function ScheduledJobsList() {
  const { detailPath } = useAdminNav('/schedules')
  const { user } = useAuth()
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const queryClient = useQueryClient()
  const [filter, setFilter] = useUrlParam<Filter>(
    'show',
    'all',
    FILTERS.map(([key]) => key),
  )
  const [search, setSearch] = useUrlSearch()
  const [hidden, setHidden] = useHiddenColumns('schedules', ['calls'])
  const now = useMinuteClock()

  // A platform admin also sees the system jobs, which have no organization.
  const listFilter = user?.is_admin
    ? { include_unscoped: true, organization: orgSlug }
    : { organization: orgSlug }
  const tasksQuery = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listScheduledTasks(listFilter, signal),
    queryKey: ['scheduler', 'tasks', listFilter],
  })
  const tasks = tasksQuery.data ?? []

  // Run history needs ownership (or scheduled_task:admin), so only the jobs
  // the caller may read are asked for. The others show no last state.
  // A system job and a job of the organization can have the same slug, so a
  // row is keyed by ID and names the organization of its own job. The
  // scheduler takes '' as "the job of no organization".
  const can = new Map(tasks.map((t) => [t.id, taskPermissions(user, t)]))
  const readable = tasks.filter((t) => can.get(t.id)!.readRuns)
  const runResults = useQueries({
    queries: readable.map((t) => ({
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        listScheduledTaskRuns(t.slug, ownOrg(t), RECENT_RUNS, signal),
      queryKey: ['scheduler', 'runs', ownOrg(t), t.slug, RECENT_RUNS],
      staleTime: 30_000,
    })),
  })
  const runsById = new Map<string, ScheduledRun[] | undefined>(
    readable.map((t, i) => [t.id, runResults[i].data]),
  )
  const stateOf = (t: ScheduledTask) => jobDisplayState(t, runsById.get(t.id))

  const toggle = useMutation({
    mutationFn: (t: ScheduledTask) =>
      t.enabled
        ? pauseScheduledTask(t.slug, ownOrg(t))
        : resumeScheduledTask(t.slug, ownOrg(t)),
    onError: (error) =>
      toast.error(extractApiErrorDetail(error, 'Could not change the job')),
    onSuccess: (t) => {
      toast.success(t.enabled ? `Resumed ${t.slug}` : `Paused ${t.slug}`)
      // Refetch, not setQueryData: an old link caches the job under the
      // selected organization, which can differ from the job's own.
      void queryClient.invalidateQueries({ queryKey: ['scheduler', 'task'] })
      return queryClient.invalidateQueries({ queryKey: ['scheduler', 'tasks'] })
    },
  })

  const matches: Record<Filter, (t: ScheduledTask) => boolean> = {
    all: () => true,
    failing: (t) => isFailing(stateOf(t)),
    paused: (t) => !t.enabled,
    system: (t) => t.kind === 'system',
  }
  const facetValues = (t: ScheduledTask, key: FacetKey): string[] => {
    if (key === 'kind') return [t.kind]
    if (key === 'enabled') return [t.enabled ? 'enabled' : 'disabled']
    if (key === 'schedule') return [triggerSummary(t.trigger)]
    if (key === 'calls')
      return [t.target.kind === 'api' ? t.target.method : 'gateway']
    const state = stateOf(t)
    return state ? [state] : []
  }
  const { facet, matches: facetMatch } = useTableFacets(
    FACET_KEYS,
    facetValues,
    tasks,
    hidden,
  )
  const facetOf = (key: FacetKey, label: string) =>
    facet(key, label, (v) => FACET_LABELS[v] ?? v)
  const query = search.toLowerCase()
  const rows = tasks.filter(
    (t) =>
      matches[filter](t) &&
      facetMatch(t) &&
      `${t.name} ${t.slug}`.toLowerCase().includes(query),
  )
  // ponytail: the accessors change every render (the last state reads the
  // runs), so useSort re-sorts each render; fine for a page of jobs.
  const sort = useSort<ScheduledTask, SortKey>(rows, {
    calls: targetSummary,
    enabled: (t) => Number(t.enabled),
    job: (t) => t.name,
    last: (t) => {
      const state = stateOf(t)
      return state && STATE_LABELS[state]
    },
    next: (t) =>
      t.enabled && t.next_run_at ? Date.parse(t.next_run_at) : null,
  })
  const header = (key: SortKey, label: string, filter?: ReactNode) =>
    sortHeader(sort, key, label, filter)

  return (
    <AdminSection
      error={tasksQuery.error}
      errorTitle="Failed to load scheduled jobs"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      headerExtras={
        <SegmentedControl
          ariaLabel="Filter"
          onValueChange={(v) => setFilter(v as Filter)}
          value={filter}
        >
          {FILTERS.map(([key, label]) => (
            <SegmentedControlItem key={key} value={key}>
              {label}
              <span className="font-medium">
                {tasks.filter(matches[key]).length}
              </span>
            </SegmentedControlItem>
          ))}
        </SegmentedControl>
      }
      onSearchChange={setSearch}
      search={search}
      searchPlaceholder="Search jobs"
    >
      <AdminTable
        columns={
          [
            {
              ...header('job', 'Job', facetOf('kind', 'Kind')),
              render: (t) => (
                <div>
                  <div className="text-primary flex items-center gap-2 font-medium">
                    {t.name}
                    {t.kind === 'system' && (
                      <Badge variant="neutral">system</Badge>
                    )}
                  </div>
                  <div className="text-tertiary font-mono text-xs">
                    {t.slug}
                  </div>
                </div>
              ),
            },
            {
              header: headerWithFilter(
                'Schedule',
                facetOf('schedule', 'Schedule'),
              ),
              key: 'schedule',
              render: (t) => {
                const days = triggerDays(t.trigger)
                return (
                  <div>
                    <span
                      title={
                        t.trigger.kind === 'cron'
                          ? t.trigger.expression
                          : undefined
                      }
                    >
                      {triggerSummary(t.trigger)}
                    </span>
                    <div className="text-tertiary mt-0.5 flex items-center gap-2 text-xs">
                      {days && <DayChips days={days} />}
                      {t.timezone}
                    </div>
                  </div>
                )
              },
            },
            {
              ...header('calls', 'Calls', facetOf('calls', 'Method')),
              render: (t) => (
                <span className="font-mono text-xs">{targetSummary(t)}</span>
              ),
            },
            {
              ...header('next', 'Next run'),
              render: (t) => {
                if (!t.enabled) {
                  return <span className="text-tertiary">Paused</span>
                }
                const next = nextRunLabel(t.next_run_at, now)
                return next ? (
                  <div title={absTime(t.next_run_at!)}>
                    <div className="whitespace-nowrap">{next.when}</div>
                    <div className="text-tertiary text-xs">{next.until}</div>
                  </div>
                ) : (
                  '—'
                )
              },
            },
            {
              ...header('last', 'Last run', facetOf('last', 'Last run')),
              render: (t) => {
                const state = stateOf(t)
                return state ? <StatePill state={state} /> : '—'
              },
            },
            {
              header: 'Recent',
              key: 'recent',
              render: (t) => <RecentRuns runs={runsById.get(t.id) ?? []} />,
            },
            {
              ...header('enabled', 'On', facetOf('enabled', 'On')),
              interactive: true,
              render: (t) => (
                <Switch
                  aria-label={`Enable ${t.name}`}
                  checked={t.enabled}
                  disabled={!can.get(t.id)?.edit || toggle.isPending}
                  onCheckedChange={() => toggle.mutate(t)}
                />
              ),
            },
          ] satisfies AdminTableColumn<ScheduledTask>[]
        }
        emptyMessage="No jobs match this filter."
        getRowHref={(t) => detailPath(jobKey(t))}
        getRowKey={(t) => t.id}
        getRowLabel={(t) => t.name}
        hiddenColumns={hidden}
        loading={tasksQuery.isLoading}
        rows={sort.sorted}
      />
    </AdminSection>
  )
}

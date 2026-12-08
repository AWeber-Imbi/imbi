import { type ReactNode, useMemo, useState } from 'react'

import { Link, useSearchParams } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import { Lock } from 'lucide-react'

import { getProjectsSlim } from '@/api/endpoints'
import type { PullRequestCounts } from '@/api/pullRequestCounts'
import { listReleasePeriods } from '@/api/releasePeriods'
import { AdminSection } from '@/components/admin/AdminSection'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { ProjectPipeline } from '@/components/ProjectsView'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Alert } from '@/components/ui/alert'
import { FilterPopover } from '@/components/ui/filter-popover'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { SortButton, useSort } from '@/components/ui/sortable'
import { headerWithFilter } from '@/components/ui/table-controls'
import { useHasPermission } from '@/hooks/useHasPermission'
import { resolveDelivery } from '@/lib/delivery'
import {
  type DeliveryStatus,
  deliveryStatuses,
  lastTerminalDeploy,
  type PipelineProject,
} from '@/lib/delivery-status'
import { settingsPath } from '@/lib/nav'
import { projectPath } from '@/lib/project-path'
import { queryKeys } from '@/lib/queryKeys'
import { formatDay } from '@/lib/releasePeriodDates'

const ALL = 'all'

const STATUSES: { id: DeliveryStatus; label: string }[] = [
  { id: 'ready', label: 'Ready to ship' },
  { id: 'deploying', label: 'Deploying' },
  { id: 'failed', label: 'Failed' },
  { id: 'held', label: 'Held' },
]

/**
 * The Pipeline tab of Work › Deployments: every project that ships, its
 * environments, unshipped merges and last terminal deploy. The status,
 * team and type filters are URL search params.
 */
// fallow-ignore-next-line complexity
export function DeliveryPipeline({
  counts,
  orgSlug,
}: {
  counts: PullRequestCounts | undefined
  orgSlug: string
}) {
  const [params, setParams] = useSearchParams()
  const [search, setSearch] = useState('')
  const [hidden, setHidden] = useHiddenColumns('deployments-pipeline')
  const status = params.get('status') ?? ALL
  // Team and type are header facets; the URL keeps them (comma lists),
  // so a filtered pipeline stays a link and a shortcut.
  const teams = listParam(params.get('team'))
  const types = listParam(params.get('type'))
  const setParam = (key: string, value: string) =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        if (value === ALL || value === '') next.delete(key)
        else next.set(key, value)
        return next
      },
      { replace: true },
    )
  const toggle = (key: string, set: Set<string>, slug: string) => {
    const next = new Set(set)
    if (next.has(slug)) next.delete(slug)
    else next.add(slug)
    setParam(key, [...next].join(','))
  }

  const projectsQuery = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => getProjectsSlim(orgSlug, signal),
    queryKey: queryKeys.projectsSlim(orgSlug),
  })
  const shipping = useMemo(
    () =>
      ((projectsQuery.data ?? []) as PipelineProject[]).filter((p) => {
        const d = resolveDelivery(p)
        return !p.archived && (d.deployable || d.releasable)
      }),
    [projectsQuery.data],
  )
  const q = search.trim().toLowerCase()
  const inTeam = (p: PipelineProject) =>
    teams.size === 0 || teams.has(p.team.slug)
  const inType = (p: PipelineProject) =>
    types.size === 0 || p.project_types.some((t) => types.has(t.slug))
  const searched = shipping.filter(
    (p) => !q || `${p.name} ${p.slug}`.toLowerCase().includes(q),
  )
  const scoped = searched.filter((p) => inTeam(p) && inType(p))
  const statusesById = new Map(scoped.map((p) => [p.id, deliveryStatuses(p)]))
  const countOf = (s: DeliveryStatus) =>
    scoped.filter((p) => statusesById.get(p.id)?.includes(s)).length
  const rows =
    status === ALL
      ? scoped
      : scoped.filter((p) =>
          statusesById.get(p.id)?.includes(status as DeliveryStatus),
        )
  const unshipped = useMemo(
    () =>
      new Map((counts?.projects ?? []).map((c) => [c.project_id, c.unshipped])),
    [counts],
  )
  const terminals = useMemo(() => counts?.environments ?? [], [counts])
  const sortKeys = useMemo(
    () => ({
      last: (p: PipelineProject) => {
        const last = lastTerminalDeploy(p, terminals)
        return last.at ? new Date(last.at) : null
      },
      name: (p: PipelineProject) => p.name,
      team: (p: PipelineProject) => p.team.name,
      type: (p: PipelineProject) =>
        p.project_types.map((t) => t.name).join(', '),
      unshipped: (p: PipelineProject) => unshipped.get(p.id) ?? 0,
    }),
    [terminals, unshipped],
  )
  const sort = useSort(rows, sortKeys, { dir: 'asc', key: 'name' })
  const header = (
    key: keyof typeof sortKeys,
    label: string,
    filter?: ReactNode,
  ) => {
    const button = (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    )
    return {
      ariaSort: sort.ariaSort(key),
      header: filter ? headerWithFilter(button, filter) : button,
      key,
    }
  }

  return (
    <div className="space-y-4">
      <HoldBanner
        held={shipping.filter((p) => p.held_environments?.length).length}
        orgSlug={orgSlug}
      />
      <AdminSection
        error={projectsQuery.error}
        errorTitle="Failed to load projects"
        headerActions={
          <ColumnPicker
            columns={OPTIONAL_COLUMNS}
            hidden={hidden}
            onChange={setHidden}
          />
        }
        headerExtras={
          <SegmentedControl
            ariaLabel="Status"
            onValueChange={(v) => setParam('status', v)}
            value={status}
          >
            <SegmentedControlItem value={ALL}>
              All {scoped.length}
            </SegmentedControlItem>
            {STATUSES.map((s) => (
              <SegmentedControlItem key={s.id} value={s.id}>
                {s.label} {countOf(s.id)}
              </SegmentedControlItem>
            ))}
          </SegmentedControl>
        }
        onSearchChange={setSearch}
        search={search}
        searchPlaceholder="Search projects"
      >
        {/* The Pipeline cell takes the free width and scrolls its cards;
            skeleton rows match the height of a loaded pipeline row. */}
        <div className="[&_tbody[aria-busy]_td]:h-18 [&_td:has(>[data-pipeline])]:w-full [&_td:has(>[data-pipeline])]:max-w-0">
          <AdminTable
            columns={(
              [
                {
                  ...header('name', 'Project'),
                  render: (p) => <ProjectCell project={p} />,
                },
                {
                  ...header(
                    'team',
                    'Team',
                    <FilterPopover
                      activeFilters={teams}
                      label="Team"
                      onClear={() => setParam('team', '')}
                      onToggle={(slug) => toggle('team', teams, slug)}
                      options={facetOptions(searched.filter(inType), (p) => [
                        [p.team.slug, p.team.name],
                      ])}
                    />,
                  ),
                  render: (p) => (
                    <span className="text-secondary text-sm">
                      {p.team.name}
                    </span>
                  ),
                },
                {
                  ...header(
                    'type',
                    'Type',
                    <FilterPopover
                      activeFilters={types}
                      label="Type"
                      onClear={() => setParam('type', '')}
                      onToggle={(slug) => toggle('type', types, slug)}
                      options={facetOptions(searched.filter(inTeam), (p) =>
                        p.project_types.map((t) => [t.slug, t.name]),
                      )}
                    />,
                  ),
                  render: (p) => (
                    <span className="text-secondary text-sm">
                      {p.project_types.map((t) => t.name).join(', ')}
                    </span>
                  ),
                },
                {
                  cellAlign: 'center',
                  header: 'Pipeline',
                  headerAlign: 'center',
                  // Its cards link to the deployments; they sit above the
                  // row link.
                  interactive: true,
                  key: 'pipeline',
                  render: (p) => (
                    <div className="flex min-w-0 justify-center" data-pipeline>
                      <ProjectPipeline project={p} />
                    </div>
                  ),
                },
                {
                  ...header('unshipped', 'Unshipped merges'),
                  cellAlign: 'right',
                  headerAlign: 'right',
                  render: (p) => (
                    <span className="font-mono text-sm tabular-nums">
                      {unshipped.get(p.id) ?? 0}
                    </span>
                  ),
                },
                {
                  ...header('last', 'Last deploy'),
                  cellAlign: 'right',
                  headerAlign: 'right',
                  render: (p) => (
                    <LastDeploy project={p} terminals={terminals} />
                  ),
                },
              ] satisfies AdminTableColumn<PipelineProject>[]
            ).filter((c) => !hidden.includes(c.key))}
            emptyMessage={
              shipping.length === 0
                ? 'No project ships yet.'
                : 'No projects match these filters.'
            }
            getRowHref={(p) => projectPath(p)}
            getRowKey={(p) => p.id}
            getRowLabel={(p) => p.name}
            loading={projectsQuery.isLoading}
            rows={sort.sorted}
          />
        </div>
      </AdminSection>
    </div>
  )
}

// The columns the user can hide; Project always shows.
const OPTIONAL_COLUMNS: [string, string][] = [
  ['team', 'Team'],
  ['type', 'Type'],
  ['pipeline', 'Pipeline'],
  ['unshipped', 'Unshipped merges'],
  ['last', 'Last deploy'],
]

/** A facet's options: each value with the rows of `list` it matches. */
function facetOptions(
  list: PipelineProject[],
  pairs: (p: PipelineProject) => string[][],
) {
  const found = new Map<string, { count: number; label: string }>()
  for (const p of list)
    for (const [slug, label] of pairs(p)) {
      const o = found.get(slug) ?? { count: 0, label }
      found.set(slug, { ...o, count: o.count + 1 })
    }
  return [...found]
    .map(([slug, o]) => ({ ...o, slug }))
    .sort((a, b) => a.label.localeCompare(b.label))
}

/**
 * The active release periods of the organization, and how many projects
 * a pending release approval holds.
 */
function HoldBanner({ held, orgSlug }: { held: number; orgSlug: string }) {
  const canRead = useHasPermission('release_period:read', orgSlug)
  const { data: periods } = useQuery({
    enabled: !!orgSlug && canRead,
    queryFn: ({ signal }) => listReleasePeriods(orgSlug, signal),
    queryKey: queryKeys.releasePeriods(orgSlug),
  })
  const active = (periods ?? []).filter((p) => p.state === 'active')
  if (active.length === 0) return null
  return (
    <Alert
      icon={Lock}
      title={`Release period: ${active.map((p) => p.name).join(', ')}`}
      variant="warning"
    >
      <p>
        {active
          .map(
            (p) =>
              `${p.environments.join(', ')} deploys are held until ${formatDay(p.end_date)}.`,
          )
          .join(' ')}{' '}
        {held === 1 ? '1 project is' : `${held} projects are`} waiting.{' '}
        <Link
          className="underline"
          to={settingsPath('release-periods', 'periods')}
        >
          Release periods
        </Link>
      </p>
    </Alert>
  )
}

function LastDeploy({
  project,
  terminals,
}: {
  project: PipelineProject
  terminals: string[]
}) {
  const last = lastTerminalDeploy(project, terminals)
  return last.inProgress ? (
    <span className="text-warning text-sm">in progress</span>
  ) : (
    <span className="text-secondary text-sm">
      <RelativeTime value={last.at} />
    </span>
  )
}

/** The comma list of a URL param as a set; empty when absent. */
function listParam(value: null | string): Set<string> {
  return new Set((value ?? '').split(',').filter((v) => v && v !== ALL))
}

function ProjectCell({ project }: { project: PipelineProject }) {
  const held = (project.held_environments ?? []).map(
    (slug) => project.environments.find((e) => e.slug === slug)?.name ?? slug,
  )
  return (
    <div className="min-w-0">
      <span className="text-primary font-medium">{project.name}</span>
      {held.length > 0 && (
        <p className="text-warning mt-1 flex items-center gap-1 text-xs">
          <Lock className="size-3" />
          held: {held.join(', ')}
        </p>
      )}
    </div>
  )
}

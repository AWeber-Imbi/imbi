import { useMemo } from 'react'

import { Link, useSearchParams } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import { Lock } from 'lucide-react'

import { getProjectsSlim } from '@/api/endpoints'
import type { PullRequestCounts } from '@/api/pullRequestCounts'
import { listReleasePeriods } from '@/api/releasePeriods'
import { ProjectPipeline } from '@/components/ProjectsView'
import { Alert } from '@/components/ui/alert'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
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
import { useHasPermission } from '@/hooks/useHasPermission'
import { resolveDelivery } from '@/lib/delivery'
import {
  type DeliveryStatus,
  deliveryStatuses,
  lastTerminalDeploy,
  type PipelineProject,
} from '@/lib/delivery-status'
import { projectPath } from '@/lib/project-path'
import { queryKeys } from '@/lib/queryKeys'
import { formatDay } from '@/lib/releasePeriodDates'
import { settingsPath } from '@/lib/nav'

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
  const status = params.get('status') ?? ALL
  const team = params.get('team') ?? ALL
  const type = params.get('type') ?? ALL
  const setParam = (key: string, value: string) =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        if (value === ALL) next.delete(key)
        else next.set(key, value)
        return next
      },
      { replace: true },
    )

  const projectsQuery = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => getProjectsSlim(orgSlug, signal),
    queryKey: queryKeys.projectsSlim(orgSlug),
  })
  const shipping = useMemo(
    () =>
      ((projectsQuery.data ?? []) as PipelineProject[])
        .filter((p) => {
          const d = resolveDelivery(p)
          return !p.archived && (d.deployable || d.releasable)
        })
        .sort((a, b) => a.name.localeCompare(b.name)),
    [projectsQuery.data],
  )
  const teams = options(shipping.map((p) => [p.team.slug, p.team.name]))
  const types = options(
    shipping.flatMap((p) => p.project_types.map((t) => [t.slug, t.name])),
  )
  const scoped = shipping.filter(
    (p) =>
      (team === ALL || p.team.slug === team) &&
      (type === ALL || p.project_types.some((t) => t.slug === type)),
  )
  const statusesById = new Map(scoped.map((p) => [p.id, deliveryStatuses(p)]))
  const countOf = (s: DeliveryStatus) =>
    scoped.filter((p) => statusesById.get(p.id)?.includes(s)).length
  const rows =
    status === ALL
      ? scoped
      : scoped.filter((p) =>
          statusesById.get(p.id)?.includes(status as DeliveryStatus),
        )
  const unshipped = new Map(
    (counts?.projects ?? []).map((c) => [c.project_id, c.unshipped]),
  )
  const terminals = counts?.environments ?? []

  if (projectsQuery.error) {
    return (
      <ErrorBanner
        error={projectsQuery.error}
        title="Failed to load projects"
      />
    )
  }
  return (
    <div className="space-y-4">
      <HoldBanner
        held={shipping.filter((p) => p.held_environments?.length).length}
        orgSlug={orgSlug}
      />
      <div className="flex flex-wrap items-center gap-3">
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
        <div className="ml-auto flex gap-2">
          <FilterSelect
            label="All teams"
            onChange={(v) => setParam('team', v)}
            options={teams}
            value={team}
          />
          <FilterSelect
            label="All project types"
            onChange={(v) => setParam('type', v)}
            options={types}
            value={type}
          />
        </div>
      </div>
      <div className="border-tertiary bg-primary overflow-hidden rounded-lg border">
        <div className="border-tertiary text-tertiary flex border-b text-xs font-medium">
          <div className="w-60 shrink-0 px-4 py-2">Project</div>
          <div className="min-w-0 flex-1 px-4 py-2 text-center">Pipeline</div>
          <div className="w-28 shrink-0 px-4 py-2 text-right">
            Unshipped merges
          </div>
          <div className="w-36 shrink-0 px-4 py-2 text-right">Last deploy</div>
        </div>
        {projectsQuery.isLoading ? (
          <div className="space-y-2 p-4">
            {Array.from({ length: 5 }).map((_, i) => (
              <Sk h={72} key={i} r={8} />
            ))}
          </div>
        ) : rows.length === 0 ? (
          <p className="text-tertiary p-8 text-center text-sm">
            No projects match these filters.
          </p>
        ) : (
          rows.map((p) => (
            <PipelineRow
              key={p.id}
              project={p}
              terminals={terminals}
              unshipped={unshipped.get(p.id) ?? 0}
            />
          ))
        )}
      </div>
    </div>
  )
}

function FilterSelect({
  label,
  onChange,
  options,
  value,
}: {
  label: string
  onChange: (value: string) => void
  options: { name: string; slug: string }[]
  value: string
}) {
  return (
    <Select onValueChange={onChange} value={value}>
      <SelectTrigger aria-label={label} className="h-8 w-44 text-xs">
        <SelectValue placeholder={label} />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={ALL}>{label}</SelectItem>
        {options.map((o) => (
          <SelectItem key={o.slug} value={o.slug}>
            {o.name}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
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

function options(pairs: string[][]): { name: string; slug: string }[] {
  return [...new Map(pairs.map(([slug, name]) => [slug, name])).entries()]
    .map(([slug, name]) => ({ name, slug }))
    .sort((a, b) => a.name.localeCompare(b.name))
}

function PipelineRow({
  project,
  terminals,
  unshipped,
}: {
  project: PipelineProject
  terminals: string[]
  unshipped: number
}) {
  const last = lastTerminalDeploy(project, terminals)
  const held = (project.held_environments ?? []).map(
    (slug) => project.environments.find((e) => e.slug === slug)?.name ?? slug,
  )
  return (
    <div className="border-tertiary flex items-center border-b last:border-b-0">
      <div className="w-60 shrink-0 px-4 py-3">
        <Link
          className="text-primary font-medium hover:underline"
          to={projectPath(project)}
        >
          {project.name}
        </Link>
        <p className="text-tertiary text-xs">
          {[
            project.team.name,
            ...project.project_types.map((t) => t.name),
          ].join(' · ')}
        </p>
        {held.length > 0 && (
          <p className="text-warning mt-1 inline-flex items-center gap-1 text-xs">
            <Lock className="size-3" />
            held: {held.join(', ')}
          </p>
        )}
      </div>
      <div className="flex min-w-0 flex-1 justify-center px-4 py-3">
        <ProjectPipeline project={project} />
      </div>
      <div className="w-28 shrink-0 px-4 py-3 text-right font-mono text-sm tabular-nums">
        {unshipped}
      </div>
      <div className="text-secondary w-36 shrink-0 px-4 py-3 text-right text-sm">
        {last.inProgress ? (
          <span className="text-warning">in progress</span>
        ) : (
          <RelativeTime value={last.at} />
        )}
      </div>
    </div>
  )
}

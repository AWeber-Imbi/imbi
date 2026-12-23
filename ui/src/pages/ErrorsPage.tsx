import { Link, useSearchParams } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import {
  Bug,
  ChevronDown,
  ChevronUp,
  ExternalLink,
  RefreshCw,
} from 'lucide-react'

import {
  type FailedProject,
  listOrgErrors,
  type OrgErrorProject,
  type OrgErrorRow,
  type OrgErrorsData,
} from '@/api/errors'
import {
  Banner,
  defaultEnvironment,
  FilterSelect,
  NotConnected,
  ProviderError,
  providerName,
  RANGE_LABEL,
  RangeControl,
  SEVERITY_CLASS,
  severityOf,
  StateBadge,
  StateCard,
  StatusSelect,
  Trend,
  useRange,
  useStatus,
} from '@/components/errors/errorParts'
import {
  ERROR_SORT,
  FACETS,
  facetValues,
  providerSort,
} from '@/components/errors/ProjectErrorsTab'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { StatCard } from '@/components/ui/stat-card'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { useTableFacets } from '@/components/ui/table-controls'
import { ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useEnvironments } from '@/hooks/useOrgResources'
import { useUrlFlag, useUrlParam, useUrlSearch } from '@/hooks/useUrlParam'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { formatCount } from '@/lib/formatCount'
import { formatRelativeDate } from '@/lib/formatDate'
import { plural } from '@/lib/plural'
import { projectPath } from '@/lib/project-path'
import { cn } from '@/lib/utils'

const ROW_SORT = {
  ...ERROR_SORT,
  project: (e: OrgErrorRow) => e.project_name,
  team: (e: OrgErrorRow) => e.team_name,
}

const ROW_FACETS = ['project', 'team', ...FACETS] as const
const PROJECT_FACETS = ['project', 'team'] as const

function rowFacets(
  row: OrgErrorRow,
  key: (typeof ROW_FACETS)[number],
): string[] {
  if (key === 'project') return [row.project_name]
  if (key === 'team') return [row.team_name]
  return facetValues(row, key)
}

/** "a", "a and b", "a, b and c". */
const sentenceList = (words: string[]) =>
  words.length < 2
    ? words.join('')
    : `${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}`

type CountField = 'errors' | 'events'

const projectFacets = (p: OrgErrorProject, key: 'project' | 'team') => [
  key === 'project' ? p.name : p.team_name,
]

const rowKey = (e: OrgErrorRow) =>
  `${e.project_id}:${e.environment ?? 'all'}:${e.id}`

export function ErrorsPage() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''
  const canRead = useHasPermission('error:read', orgSlug)
  return (
    <ZonePage>
      {canRead ? (
        <OrgErrors key={orgSlug} orgSlug={orgSlug} />
      ) : (
        <StateCard title="You cannot see errors">
          Ask an organization admin for error:read.
        </StateCard>
      )}
    </ZonePage>
  )
}

const RAIL: Record<string, string> = {
  critical: 'bg-danger',
  high: 'bg-danger',
  medium: 'bg-warning',
}

/** What an open row shows. */
function ErrorRowFacts({
  environment,
  error: e,
  href,
  provider,
}: {
  environment: string
  error: OrgErrorRow
  href: string
  provider: string
}) {
  const facts = [
    [`${provider} ID`, e.short_id ?? e.id],
    [
      'First seen',
      [
        e.first_seen ? formatRelativeDate(e.first_seen) : '—',
        e.first_release && `in ${e.first_release}`,
      ]
        .filter(Boolean)
        .join(' '),
    ],
    [provider === 'PostHog' ? 'Severity' : 'Priority', severityOf(e)],
    ['Team', e.team_name],
    ['Assignee', e.assignee ?? 'Unassigned'],
    ['Environment', e.environment ?? environment],
  ]
  return (
    <TableRow className="bg-secondary">
      <TableCell className="py-4 pr-5 pl-14" colSpan={10}>
        <div className="flex flex-wrap items-end gap-x-10 gap-y-4 text-sm">
          {facts.map(([name, value]) => (
            <div key={name}>
              <div className="text-secondary text-xs">{name}</div>
              <div className="mt-0.5">{value}</div>
            </div>
          ))}
          {e.started_after_deploy && (
            <div className="text-warning">Started after a deploy</div>
          )}
          <div className="ml-auto flex gap-2">
            <Button asChild variant="outline">
              <Link to={href}>Open error</Link>
            </Button>
            <Button asChild variant="ghost">
              <a href={e.url} rel="noreferrer" target="_blank">
                {provider}
                <ExternalLink className="size-3.5" />
              </a>
            </Button>
          </div>
        </div>
      </TableCell>
    </TableRow>
  )
}

/** One error: a row that opens in place. */
function ErrorRowItem({
  environment,
  error: e,
  href,
  isOpen,
  onToggle,
  provider,
}: {
  /** The environment of the list, for a row that names none. */
  environment: string
  error: OrgErrorRow
  href: string
  isOpen: boolean
  onToggle: () => void
  provider: string
}) {
  const posthog = provider === 'PostHog'
  const Chevron = isOpen ? ChevronUp : ChevronDown
  return (
    <>
      <TableRow
        className={cn('cursor-pointer', isOpen && 'bg-secondary')}
        onClick={onToggle}
      >
        <SeverityMarker severity={e.severity} />
        <TableCell className="max-w-40">
          <div className="truncate font-medium">{e.project_name}</div>
          <div className="text-secondary truncate font-mono text-xs">
            {e.first_release}
          </div>
        </TableCell>
        <TableCell className="w-full max-w-0">
          <div className="truncate">{e.title}</div>
          <div className="text-secondary truncate font-mono text-xs">
            {e.location}
          </div>
        </TableCell>
        <TableCell>
          {posthog ? (
            <span className={SEVERITY_CLASS[e.severity ?? '']}>
              {severityOf(e)}
            </span>
          ) : (
            <StateBadge row={e} />
          )}
        </TableCell>
        <TableCell>
          <Trend values={e.trend} />
        </TableCell>
        <TableCell className="text-right tabular-nums">
          {formatCount(e.events)}
        </TableCell>
        <TableCell className="text-right tabular-nums">
          {e.users == null ? '—' : formatCount(e.users)}
        </TableCell>
        <TableCell className="text-secondary text-right text-xs whitespace-nowrap">
          <RelativeTime value={e.last_seen} />
        </TableCell>
        <TableCell className="w-8">
          <Button
            aria-expanded={isOpen}
            aria-label={`${e.title} in ${e.project_name}`}
            className="size-6 p-0"
            onClick={(event) => {
              event.stopPropagation()
              onToggle()
            }}
            variant="ghost"
          >
            <Chevron className="size-4" />
          </Button>
        </TableCell>
      </TableRow>
      {isOpen && (
        <ErrorRowFacts
          environment={environment}
          error={e}
          href={href}
          provider={provider}
        />
      )}
    </>
  )
}

function ErrorRows({
  environment,
  provider,
  rows,
  source,
}: {
  environment: string
  provider: string
  rows: OrgErrorRow[]
  source: string
}) {
  const [open, setOpen] = useUrlParam('row', '')
  const [range] = useRange()
  const facets = useTableFacets(ROW_FACETS, rowFacets, rows)
  const sort = useSort(rows.filter(facets.matches), ROW_SORT, {
    dir: 'desc',
    key: 'last_seen',
  })
  const head = (
    key: keyof typeof ROW_SORT,
    label: string,
    facet?: (typeof ROW_FACETS)[number],
    className?: string,
  ) => {
    const { ariaSort, header } = sortHeader(
      sort,
      key,
      label,
      facet && facets.facet(facet, label),
    )
    return (
      <TableHead aria-sort={ariaSort} className={className}>
        {header}
      </TableHead>
    )
  }
  // The filters with no column of their own sit above the table.
  const bar = (key: (typeof ROW_FACETS)[number], label: string) =>
    facets.facet(key, label, undefined, undefined, 'button')
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-2">
        {bar('project', 'Project')}
        {bar('team', 'Team')}
        {bar('release', 'Release')}
        {bar('assignee', 'Assignee')}
        {rows.some((e) => e.environment) && bar('environment', 'Environment')}
      </div>
      <Card>
        <CardContent className="p-0">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="w-1 p-0" />
                <TableHead className="w-8 px-1" />
                {head('project', 'Project')}
                {head('error', 'Error')}
                {provider === 'PostHog'
                  ? head('severity', 'Severity', 'severity')
                  : head('state', 'State', 'state')}
                <TableHead>Trend</TableHead>
                {head('events', 'Events', undefined, 'text-right')}
                {head('users', 'Users', undefined, 'text-right')}
                {head('last_seen', 'Last seen', undefined, 'text-right')}
                <TableHead className="w-8" />
              </TableRow>
            </TableHeader>
            <TableBody>
              {sort.sorted.length === 0 && (
                <TableRow>
                  <TableCell
                    className="text-muted-foreground py-12 text-center"
                    colSpan={10}
                  >
                    No errors match these filters.
                  </TableCell>
                </TableRow>
              )}
              {sort.sorted.map((e) => {
                const key = rowKey(e)
                const project = { id: e.project_id, slug: e.project_slug }
                return (
                  <ErrorRowItem
                    environment={environment}
                    error={e}
                    href={`${projectPath(project, 'errors', source, e.environment ?? 'all', encodeURIComponent(e.id))}${range === '7d' ? '' : `?range=${range}`}`}
                    isOpen={open === key}
                    key={key}
                    onToggle={() => setOpen(open === key ? '' : key)}
                    provider={provider}
                  />
                )
              })}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </div>
  )
}

/** "3 of 5 PostHog projects answered", for each source with failures. */
function FailedBanners({
  failed,
  onRetry,
  projects,
  sources,
}: {
  failed: FailedProject[]
  onRetry: () => void
  projects: OrgErrorProject[]
  sources: { provider: string; slug: string }[]
}) {
  return sources.map((s) => {
    const lost = failed.filter((f) => f.source === s.slug)
    if (lost.length === 0) return null
    const answered = projects.filter((p) => p.counts?.[s.slug]).length
    const names = sentenceList(lost.map((f) => f.name))
    return (
      <Banner key={s.slug}>
        <span>
          <strong>
            {answered} of {answered + lost.length} {providerName(s.provider)}{' '}
            projects answered.
          </strong>{' '}
          {names}{' '}
          {lost.every((f) => f.reason === 'timeout')
            ? 'timed out'
            : 'did not answer'}
          . Totals leave them out.
        </span>
        <Button
          className="ml-auto"
          onClick={onRetry}
          size="sm"
          variant="outline"
        >
          {plural(lost.length, {
            one: 'Retry # project',
            other: 'Retry # projects',
          })}
        </Button>
      </Banner>
    )
  })
}

/** "1 new, 2 regressed" for each project that has such a row. */
function newAndRegressed(rows: OrgErrorRow[]): Map<string, string> {
  const counts = new Map<string, { new: number; regressed: number }>()
  for (const { project_id, substatus } of rows) {
    if (substatus !== 'new' && substatus !== 'regressed') continue
    const found = counts.get(project_id) ?? { new: 0, regressed: 0 }
    found[substatus] += 1
    counts.set(project_id, found)
  }
  return new Map(
    [...counts].map(([id, c]) => [
      id,
      [c.new && `${c.new} new`, c.regressed && `${c.regressed} regressed`]
        .filter(Boolean)
        .join(', '),
    ]),
  )
}

function ProjectRows({
  failed,
  notable,
  projects,
  sources,
}: {
  failed: FailedProject[]
  /** "2 new, 1 regressed" by project id, for the shown source. */
  notable: { slug: string; text: Map<string, string> }
  projects: OrgErrorProject[]
  sources: { provider: string; slug: string }[]
}) {
  const facets = useTableFacets(PROJECT_FACETS, projectFacets, projects)
  const accessors: Record<
    string,
    (p: OrgErrorProject) => null | number | string | undefined
  > = {
    deploy: (p) =>
      p.last_production_deploy ? Date.parse(p.last_production_deploy) : null,
    project: (p) => p.name,
    team: (p) => p.team_name,
  }
  for (const s of sources) {
    accessors[`${s.slug}-errors`] = (p) => p.counts?.[s.slug]?.errors
    accessors[`${s.slug}-events`] = (p) => p.counts?.[s.slug]?.events
  }
  const sort = useSort(
    projects.filter(facets.matches),
    accessors,
    undefined,
    'p',
  )
  const header = (key: string, label: string, facet?: 'project' | 'team') =>
    sortHeader(sort, key, label, facet && facets.facet(facet, label))
  const count = (p: OrgErrorProject, slug: string, field: CountField) => {
    const value = p.counts?.[slug]?.[field]
    if (value !== undefined) return formatCount(value)
    const lost = failed.some(
      (f) => f.project_id === p.project_id && f.source === slug,
    )
    return (
      <span className="text-secondary text-xs">
        {lost ? 'No answer' : 'Not connected'}
      </span>
    )
  }
  const columns: AdminTableColumn<OrgErrorProject>[] = [
    {
      ...header('project', 'Project', 'project'),
      render: (p) => (
        <Link
          className="font-medium hover:underline"
          to={projectPath({ id: p.project_id, slug: p.slug }, 'errors')}
        >
          {p.name}
        </Link>
      ),
    },
    { ...header('team', 'Team', 'team'), render: (p) => p.team_name },
    {
      ...header('deploy', 'Last production deploy'),
      render: (p) => <RelativeTime value={p.last_production_deploy} />,
    },
    // One pair of columns for each provider: their counts never add up.
    ...sources.flatMap((s) =>
      (['errors', 'events'] as const).map((field) => ({
        ...header(`${s.slug}-${field}`, `${providerName(s.provider)} ${field}`),
        cellAlign: 'right' as const,
        render: (p: OrgErrorProject) => (
          <>
            {count(p, s.slug, field)}
            {field === 'errors' && s.slug === notable.slug && (
              <div className="text-secondary text-xs">
                {notable.text.get(p.project_id)}
              </div>
            )}
          </>
        ),
      })),
    ),
  ]
  return (
    <AdminTable
      columns={columns}
      emptyMessage="No projects match these filters."
      getRowKey={(p) => p.project_id}
      rows={sort.sorted}
    />
  )
}

/** The rail and the icon that show how severe a row is. */
function SeverityMarker({ severity }: { severity?: null | string }) {
  const severe = severity === 'high' || severity === 'critical'
  return (
    <>
      <TableCell className="w-1 p-0">
        <span
          aria-hidden
          className={cn(
            'block h-10 w-1 rounded-r',
            RAIL[severity ?? ''] ?? 'bg-tertiary',
          )}
        />
      </TableCell>
      <TableCell className="w-8 px-1">
        <span
          className={cn(
            'flex size-6.5 items-center justify-center rounded-md',
            severe ? 'bg-danger text-danger' : 'bg-secondary text-secondary',
          )}
        >
          <Bug aria-hidden className="size-3.5" />
        </span>
      </TableCell>
    </>
  )
}

/** No errors at any source, and every source answered. */
const isQuiet = (p: OrgErrorProject, failed: FailedProject[]) =>
  Object.values(p.counts ?? {}).every((c) => c.errors === 0) &&
  !failed.some((f) => f.project_id === p.project_id)

/** The projects that the table lists: those with something to read. */
const quietLast = (projects: OrgErrorProject[], failed: FailedProject[]) =>
  projects.filter((p) => !isQuiet(p, failed))

// fallow-ignore-next-line complexity
function OrgErrors({ orgSlug }: { orgSlug: string }) {
  const environments = useEnvironments(orgSlug)
  const envs = environments.data ?? []
  const [env, setEnv] = useUrlParam(
    'env',
    defaultEnvironment(envs.map((e) => e.slug)),
  )
  const [source, setSource] = useUrlParam('source', '')
  const [view, setView] = useUrlParam<string>('view', 'errors', [
    'errors',
    'projects',
  ])
  const [unconnected, showUnconnected] = useUrlFlag('unconnected')
  const [, patch] = useUrlPatch()
  const [range, setRange] = useRange()
  const [status, setStatus] = useStatus()
  const [search, setSearch] = useUrlSearch('q')
  const [params] = useSearchParams()
  const request = {
    environment: env === 'all' ? undefined : env,
    q: params.get('q') || undefined,
    range,
    source: source || undefined,
    status,
    ...providerSort(params),
  }
  const query = useQuery({
    // The default environment is known only when they are loaded.
    enabled: !environments.isPending,
    queryFn: ({ signal }) => listOrgErrors(orgSlug, request, signal),
    queryKey: ['orgErrors', orgSlug, request],
    refetchOnWindowFocus: false,
    retry: false,
  })
  const data = query.data
  if (query.isError)
    return (
      <ProviderError
        error={query.error}
        onRetry={() => void query.refetch()}
        projectName="This organization"
        projectSettings="/projects"
        provider={providerName(source)}
      />
    )
  if (data && data.sources.length === 0) return <NotConnected />

  const shown = data?.sources.find((s) => s.slug === data.source)
  const provider = providerName(shown?.provider)
  const rows = data?.rows ?? []
  const slug = data?.source ?? ''
  const connected = (data?.projects ?? []).filter((p) => p.counts?.[slug])
  const total = connected.reduce(
    (t, p) => t + (p.counts?.[slug]?.errors ?? 0),
    0,
  )
  const notable = rows.filter((e) =>
    shown?.provider === 'posthog'
      ? e.severity === 'critical' || e.severity === 'high'
      : e.substatus === 'new' || e.substatus === 'regressed',
  ).length
  const failed = data?.failed ?? []

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatCard
          label={`${status === 'all' ? 'All' : status} errors, ${provider}`}
          loading={!data}
          value={formatCount(total)}
        />
        <StatCard
          label={
            shown?.provider === 'posthog'
              ? 'Critical or high'
              : 'New or regressed'
          }
          loading={!data}
          value={formatCount(notable)}
        />
        <StatCard
          label={`Projects with errors, of ${connected.length}`}
          loading={!data}
          value={formatCount(
            connected.filter((p) => (p.counts?.[slug]?.errors ?? 0) > 0).length,
          )}
        />
        <StatCard
          label="Started after a deploy"
          loading={!data}
          value={formatCount(rows.filter((e) => e.started_after_deploy).length)}
        />
      </div>

      <div className="flex flex-wrap items-center gap-2">
        {data && data.sources.length > 1 && (
          <SegmentedControl
            aria-label="Source"
            onValueChange={setSource}
            value={slug}
          >
            {data.sources.map((s) => (
              <SegmentedControlItem key={s.slug} value={s.slug}>
                {providerName(s.provider)}
              </SegmentedControlItem>
            ))}
          </SegmentedControl>
        )}
        <RangeControl onChange={setRange} value={range} />
        <StatusSelect onChange={setStatus} value={status} />
        <FilterSelect
          label="Environment"
          onChange={setEnv}
          options={[
            ...envs.map((e) => [e.slug, e.name] as const),
            ['all', 'All environments'] as const,
          ]}
          value={env}
        />
        <Input
          aria-label="Search errors"
          className="h-9 w-64"
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search title or location"
          type="search"
          value={search}
        />
        <Button
          aria-label="Refresh errors"
          disabled={query.isFetching}
          onClick={() => void query.refetch()}
          size="sm"
          variant="ghost"
        >
          <RefreshCw
            className={`size-4 ${query.isFetching ? 'animate-spin' : ''}`}
          />
        </Button>
        <SegmentedControl
          aria-label="View"
          className="ml-auto"
          onValueChange={setView}
          value={view}
        >
          <SegmentedControlItem value="errors">Errors</SegmentedControlItem>
          <SegmentedControlItem value="projects">Projects</SegmentedControlItem>
        </SegmentedControl>
      </div>

      {data && (
        <FailedBanners
          failed={failed}
          onRetry={() => void query.refetch()}
          projects={data.projects ?? []}
          sources={data.sources ?? []}
        />
      )}

      {!data ? (
        <StateCard title="Reading the errors of every project" />
      ) : view === 'errors' ? (
        <>
          <ErrorRows
            environment={
              env === 'all'
                ? 'All environments'
                : (envs.find((e) => e.slug === env)?.name ?? env)
            }
            provider={provider}
            rows={rows}
            source={slug}
          />
          <p className="text-secondary text-center text-xs" role="status">
            {total > rows.length
              ? `First ${formatCount(rows.length)} of ${formatCount(total)} errors, last ${RANGE_LABEL[range]}`
              : `${formatCount(rows.length)} errors, last ${RANGE_LABEL[range]}`}
          </p>
        </>
      ) : (
        <ProjectRows
          failed={failed}
          notable={{ slug, text: newAndRegressed(rows) }}
          projects={[
            ...quietLast(data.projects ?? [], failed),
            ...(unconnected ? (data.unconnected ?? []) : []),
          ]}
          sources={data.sources ?? []}
        />
      )}
      {data && (
        <p className="text-secondary text-center text-xs">
          {view === 'projects' && quietText(data, failed)}
          {!!data.without_provider && (
            <>
              {plural(data.without_provider, {
                one: '# project has no error provider.',
                other: '# projects have no error provider.',
              })}{' '}
              {view === 'projects' && unconnected ? (
                <Button
                  className="h-auto p-0 text-xs"
                  onClick={() => showUnconnected(false)}
                  variant="link"
                >
                  Hide them
                </Button>
              ) : (
                <Button
                  className="h-auto p-0 text-xs"
                  onClick={() => patch({ unconnected: '1', view: 'projects' })}
                  variant="link"
                >
                  Show them
                </Button>
              )}
            </>
          )}
        </p>
      )}
    </div>
  )
}

/** "44 projects on Sentry have no unresolved errors." */
function quietText(data: OrgErrorsData, failed: FailedProject[]): string {
  const quiet = (data.projects ?? []).filter((p) => isQuiet(p, failed))
  const parts = (data.sources ?? []).flatMap((s) => {
    const n = quiet.filter((p) => p.counts?.[s.slug]).length
    return n
      ? [
          `${plural(n, { one: '# project', other: '# projects' })} on ${providerName(s.provider)}`,
        ]
      : []
  })
  return parts.length
    ? `${sentenceList(parts)} with no errors are not listed. `
    : ''
}

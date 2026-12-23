import { Fragment } from 'react'

import { Link, useSearchParams } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import {
  ChevronDown,
  ChevronRight,
  ExternalLink,
  RefreshCw,
} from 'lucide-react'

import {
  listOrgErrors,
  type OrgErrorProject,
  type OrgErrorRow,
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
import { useUrlParam, useUrlSearch } from '@/hooks/useUrlParam'
import { formatCount } from '@/lib/formatCount'
import { projectPath } from '@/lib/project-path'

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

function ErrorRows({
  provider,
  rows,
  source,
}: {
  provider: string
  rows: OrgErrorRow[]
  source: string
}) {
  const [open, setOpen] = useUrlParam('row', '')
  const [range] = useRange()
  const [params] = useSearchParams()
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
  const posthog = provider === 'PostHog'
  const hasEnv = rows.some((e) => e.environment)
  const span = hasEnv ? 11 : 10
  return (
    <Card>
      <CardContent className="p-0">
        <Table>
          <TableHeader>
            <TableRow>
              {head('project', 'Project', 'project')}
              {head('error', 'Error')}
              {posthog
                ? head('severity', 'Severity', 'severity')
                : head('state', 'State', 'state')}
              {head('team', 'Team', 'team')}
              <TableHead>Trend</TableHead>
              {head('events', 'Events', undefined, 'text-right')}
              {head('users', 'Users', undefined, 'text-right')}
              {head('first_seen', 'First seen', 'release')}
              {head('last_seen', 'Last seen')}
              {head('assignee', 'Assignee', 'assignee')}
              {hasEnv && head('environment', 'Environment', 'environment')}
            </TableRow>
          </TableHeader>
          <TableBody>
            {sort.sorted.length === 0 && (
              <TableRow>
                <TableCell
                  className="text-muted-foreground py-12 text-center"
                  colSpan={span}
                >
                  No errors match these filters.
                </TableCell>
              </TableRow>
            )}
            {sort.sorted.map((e) => {
              const key = rowKey(e)
              const isOpen = open === key
              const Chevron = isOpen ? ChevronDown : ChevronRight
              const project = { id: e.project_id, slug: e.project_slug }
              return (
                <Fragment key={key}>
                  <TableRow>
                    <TableCell>
                      <Button
                        aria-expanded={isOpen}
                        className="h-auto gap-1 p-0 font-medium"
                        onClick={() => setOpen(isOpen ? '' : key)}
                        variant="ghost"
                      >
                        <Chevron className="size-3.5" />
                        {e.project_name}
                      </Button>
                    </TableCell>
                    <TableCell>
                      <div className="max-w-md">
                        <div className="truncate font-medium">{e.title}</div>
                        <div className="text-secondary truncate font-mono text-xs">
                          {e.location}
                        </div>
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
                    <TableCell>{e.team_name}</TableCell>
                    <TableCell>
                      <Trend values={e.trend} />
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      {formatCount(e.events)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      {e.users == null ? '—' : formatCount(e.users)}
                    </TableCell>
                    <TableCell>
                      <RelativeTime value={e.first_seen} />
                      <div className="text-secondary font-mono text-xs">
                        {e.first_release}
                      </div>
                    </TableCell>
                    <TableCell>
                      <RelativeTime value={e.last_seen} />
                    </TableCell>
                    <TableCell>{e.assignee ?? 'Unassigned'}</TableCell>
                    {hasEnv && <TableCell>{e.environment ?? '—'}</TableCell>}
                  </TableRow>
                  {isOpen && (
                    <TableRow className="bg-secondary">
                      <TableCell colSpan={span}>
                        <div className="flex flex-wrap items-center gap-x-6 gap-y-2 text-sm">
                          {[
                            ['ID', e.short_id ?? e.id],
                            ['First seen', e.first_release ?? '—'],
                            [posthog ? 'Severity' : 'Priority', severityOf(e)],
                            ['Team', e.team_name],
                            ['Assignee', e.assignee ?? 'Unassigned'],
                            [
                              'Environment',
                              e.environment ?? params.get('env') ?? 'Default',
                            ],
                          ].map(([k, v]) => (
                            <div key={k}>
                              <div className="text-tertiary text-xs">{k}</div>
                              <div>{v}</div>
                            </div>
                          ))}
                          {e.started_after_deploy && (
                            <div className="text-warning">
                              Started after a deploy
                            </div>
                          )}
                          <div className="ml-auto flex gap-2">
                            <Button asChild size="sm">
                              <Link
                                to={`${projectPath(project, 'errors', source, e.environment ?? 'all', encodeURIComponent(e.id))}${range === '7d' ? '' : `?range=${range}`}`}
                              >
                                Open error
                              </Link>
                            </Button>
                            <Button asChild size="sm" variant="outline">
                              <a href={e.url} rel="noreferrer" target="_blank">
                                {provider}
                                <ExternalLink className="size-3.5" />
                              </a>
                            </Button>
                          </div>
                        </div>
                      </TableCell>
                    </TableRow>
                  )}
                </Fragment>
              )
            })}
          </TableBody>
        </Table>
      </CardContent>
    </Card>
  )
}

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
  const connected = (data?.projects ?? []).filter((p) => p.counts[slug])
  const total = connected.reduce((t, p) => t + p.counts[slug].errors, 0)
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
            connected.filter((p) => p.counts[slug].errors > 0).length,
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

      {failed.length > 0 && (
        <Banner>
          <span>
            {failed.map((f) => f.name).join(', ')} did not answer. Totals leave
            them out.
          </span>
          <Button
            className="ml-auto"
            onClick={() => void query.refetch()}
            size="sm"
            variant="outline"
          >
            Retry
          </Button>
        </Banner>
      )}

      {!data ? (
        <StateCard title="Reading the errors of every project" />
      ) : view === 'errors' ? (
        <>
          <ErrorRows provider={provider} rows={rows} source={slug} />
          <p className="text-secondary text-center text-xs" role="status">
            {total > rows.length
              ? `First ${formatCount(rows.length)} of ${formatCount(total)} errors, last ${RANGE_LABEL[range]}`
              : `${formatCount(rows.length)} errors, last ${RANGE_LABEL[range]}`}
          </p>
        </>
      ) : (
        <ProjectRows projects={data.projects} sources={data.sources} />
      )}
      {!!data?.without_provider && (
        <p className="text-secondary text-center text-xs">
          {formatCount(data.without_provider)} projects have no error provider.
        </p>
      )}
    </div>
  )
}

function ProjectRows({
  projects,
  sources,
}: {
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
    accessors[`${s.slug}-errors`] = (p) => p.counts[s.slug]?.errors
    accessors[`${s.slug}-events`] = (p) => p.counts[s.slug]?.events
  }
  const sort = useSort(
    projects.filter(facets.matches),
    accessors,
    undefined,
    'p',
  )
  const header = (key: string, label: string, facet?: 'project' | 'team') =>
    sortHeader(sort, key, label, facet && facets.facet(facet, label))
  const count = (value?: number) =>
    value === undefined ? (
      <span className="text-secondary text-xs">No data</span>
    ) : (
      formatCount(value)
    )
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
        render: (p: OrgErrorProject) => count(p.counts[s.slug]?.[field]),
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

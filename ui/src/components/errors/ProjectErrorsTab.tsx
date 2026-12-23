import { Link, useSearchParams } from 'react-router-dom'

import { useQueries, useQuery } from '@tanstack/react-query'
import { RefreshCw } from 'lucide-react'

import { listProjectPlugins } from '@/api/endpoints'
import {
  type ErrorListParams,
  type ErrorRow,
  listProjectErrors,
} from '@/api/errors'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { useTableFacets } from '@/components/ui/table-controls'
import { useUrlParam, useUrlSearch } from '@/hooks/useUrlParam'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { apiErrorCode } from '@/lib/apiError'
import { formatCount } from '@/lib/formatCount'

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
  severityRank,
  StateBadge,
  StateCard,
  stateOf,
  StatusSelect,
  Trend,
  useRange,
  useStatus,
} from './errorParts'
import { LinkProject } from './LinkProject'

const time = (value?: null | string) => (value ? Date.parse(value) : null)

export const ERROR_SORT = {
  assignee: (e: ErrorRow) => e.assignee,
  environment: (e: ErrorRow) => e.environment,
  error: (e: ErrorRow) => e.title,
  events: (e: ErrorRow) => e.events,
  first_seen: (e: ErrorRow) => time(e.first_seen),
  last_seen: (e: ErrorRow) => time(e.last_seen),
  sessions: (e: ErrorRow) => e.sessions,
  severity: severityRank,
  state: stateOf,
  users: (e: ErrorRow) => e.users,
}

const PROVIDER_SORTS = ['events', 'first_seen', 'last_seen', 'users'] as const

export const FACETS = [
  'state',
  'severity',
  'assignee',
  'release',
  'environment',
] as const

interface Props {
  environments: { name: string; slug: string }[]
  orgSlug: string
  projectBase: string
  projectId: string
  /** The dashboard URL of the project at each integration, by slug. */
  projectLinks?: Record<string, string>
  projectName: string
  projectSlug: string
}

export function facetValues(
  row: ErrorRow,
  key: (typeof FACETS)[number],
): string[] {
  switch (key) {
    case 'assignee':
      return [row.assignee || 'Unassigned']
    case 'environment':
      return row.environment ? [row.environment] : []
    case 'release':
      return [row.first_release || 'No release']
    case 'severity':
      return [severityOf(row)]
    case 'state':
      return [stateOf(row)]
  }
}

// fallow-ignore-next-line complexity
export function ProjectErrorsTab({
  environments,
  orgSlug,
  projectBase,
  projectId,
  projectLinks,
  projectName,
  projectSlug,
}: Props) {
  const plugins = useQuery({
    queryFn: ({ signal }) => listProjectPlugins(orgSlug, projectId, signal),
    queryKey: ['project-plugins', orgSlug, projectId],
    staleTime: 5 * 60 * 1000,
  })
  const sources = (plugins.data ?? []).flatMap((p) =>
    p.plugin_type === 'errors' && p.integration_slug
      ? [
          {
            isDefault: p.default,
            provider: p.plugin_slug,
            slug: p.integration_slug,
          },
        ]
      : [],
  )
  const [urlSource, setSource] = useUrlParam('source', '')
  const selected =
    sources.find((s) => s.slug === urlSource) ??
    sources.find((s) => s.isDefault) ??
    sources[0]

  const [range, setRange] = useRange()
  const [status, setStatus] = useStatus()
  const fallbackEnv = defaultEnvironment(environments.map((e) => e.slug))
  const [env, setEnv] = useUrlParam('env', fallbackEnv)
  const [search, setSearch] = useUrlSearch('q')
  const [params] = useSearchParams()
  const [, patch] = useUrlPatch()
  const request = {
    environment: env === 'all' ? undefined : env,
    q: params.get('q') || undefined,
    range,
    status,
    ...providerSort(params),
  }
  const lists = useQueries({
    queries: sources.map((s) => ({
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        listProjectErrors(
          orgSlug,
          projectId,
          { ...request, source: s.slug },
          signal,
        ),
      queryKey: ['projectErrors', orgSlug, projectId, s.slug, request],
      refetchOnWindowFocus: false,
      retry: false,
    })),
  })
  const bySource = new Map(sources.map((s, i) => [s.slug, lists[i]]))
  const own = selected && bySource.get(selected.slug)
  // When the selected provider fails and another answers, show that one.
  const fallback =
    own?.isError && apiErrorCode(own.error) !== 'not_mapped'
      ? sources.find((s) => bySource.get(s.slug)?.data)
      : undefined
  const shown = fallback ?? selected
  const query = shown && bySource.get(shown.slug)
  const failed = sources.filter(
    (s) =>
      s.slug !== shown?.slug &&
      bySource.get(s.slug)?.isError &&
      apiErrorCode(bySource.get(s.slug)?.error) !== 'not_mapped',
  )

  const rows = query?.data?.errors ?? []
  const facets = useTableFacets(FACETS, facetValues, rows)
  const sort = useSort(rows.filter(facets.matches), ERROR_SORT, {
    dir: 'desc',
    key: 'last_seen',
  })

  if (plugins.isError)
    return (
      <StateCard title="Could not load the integrations of this project">
        <Button onClick={() => void plugins.refetch()} variant="outline">
          Retry
        </Button>
      </StateCard>
    )
  if (plugins.isSuccess && !selected) return <NotConnected />

  const provider = providerName(shown?.provider)
  const posthog = shown?.provider === 'posthog'
  const href = (row: ErrorRow) =>
    `${projectBase}/errors/${shown?.slug}/${row.environment ?? 'all'}/${encodeURIComponent(row.id)}${range === '7d' ? '' : `?range=${range}`}`
  const header = (
    key: keyof typeof ERROR_SORT,
    label: string,
    facet?: (typeof FACETS)[number],
  ) => sortHeader(sort, key, label, facet && facets.facet(facet, label))

  const columns: AdminTableColumn<ErrorRow>[] = [
    {
      ...header('error', 'Error'),
      render: (e) => (
        <div className="max-w-md">
          <Link
            className="text-primary relative z-10 block truncate font-medium hover:underline"
            to={href(e)}
          >
            {e.title}
          </Link>
          <div className="text-secondary truncate font-mono text-xs">
            {[e.short_id, e.location].filter(Boolean).join(' · ')}
          </div>
        </div>
      ),
    },
    {
      ...header('state', 'State', 'state'),
      render: (e) => <StateBadge row={e} />,
    },
    {
      ...header('severity', posthog ? 'Severity' : 'Priority', 'severity'),
      render: (e) => (
        <span className={SEVERITY_CLASS[e.severity ?? ''] ?? 'text-secondary'}>
          {severityOf(e)}
        </span>
      ),
    },
    ...(rows.some((e) => e.environment)
      ? [
          {
            ...header('environment', 'Environment', 'environment'),
            render: (e: ErrorRow) => e.environment ?? '—',
          },
        ]
      : []),
    {
      header: range === '24h' ? 'Trend, 24h' : `Trend, ${range}`,
      key: 'trend',
      render: (e) => <Trend values={e.trend} />,
    },
    {
      ...header('events', 'Events'),
      cellAlign: 'right',
      render: (e) => formatCount(e.events),
    },
    {
      ...header('users', 'Users'),
      cellAlign: 'right',
      render: (e) => (e.users == null ? '—' : formatCount(e.users)),
    },
    ...(posthog
      ? [
          {
            ...header('sessions', 'Sessions'),
            cellAlign: 'right' as const,
            render: (e: ErrorRow) =>
              e.sessions == null ? '—' : formatCount(e.sessions),
          },
        ]
      : []),
    {
      ...header('first_seen', 'First seen', 'release'),
      render: (e) => (
        <>
          <RelativeTime value={e.first_seen} />
          <div className="text-secondary font-mono text-xs">
            {e.first_release}
          </div>
        </>
      ),
    },
    {
      ...header('last_seen', 'Last seen'),
      render: (e) => <RelativeTime value={e.last_seen} />,
    },
    {
      ...header('assignee', 'Assignee', 'assignee'),
      render: (e) => (
        <span className="text-secondary">{e.assignee || 'Unassigned'}</span>
      ),
    },
  ]

  const data = query?.data
  const filtered =
    !!request.q || sort.sorted.length !== rows.length || status !== 'unresolved'

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        {sources.length > 1 && (
          <SegmentedControl
            aria-label="Source"
            onValueChange={(v) => {
              // The columns change with the source.
              patch({ dir: null, sort: null })
              setSource(v)
            }}
            value={selected?.slug ?? ''}
          >
            {sources.map((s) => (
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
            ...environments.map((e) => [e.slug, e.name] as const),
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
        <div className="text-secondary ml-auto flex items-center gap-1 text-xs">
          {data && (
            <span>
              Read from {provider} <RelativeTime value={data.read_at} />
            </span>
          )}
          <Button
            aria-label="Refresh errors"
            disabled={query?.isFetching}
            onClick={() => lists.forEach((l) => void l.refetch())}
            size="sm"
            variant="ghost"
          >
            <RefreshCw
              className={`size-4 ${query?.isFetching ? 'animate-spin' : ''}`}
            />
          </Button>
        </div>
      </div>

      {failed.map((s) => (
        <Banner key={s.slug}>
          <span>
            <strong>{providerName(s.provider)} did not answer.</strong> The{' '}
            {provider} errors below are complete.
          </span>
          <Button
            className="ml-auto"
            onClick={() => void bySource.get(s.slug)?.refetch()}
            size="sm"
            variant="outline"
          >
            Retry {providerName(s.provider)}
          </Button>
        </Banner>
      ))}

      {query?.isError ? (
        <ProviderError
          error={query.error}
          externalUrl={projectLinks?.[shown?.slug ?? '']}
          linkPicker={
            <LinkProject
              orgSlug={orgSlug}
              projectId={projectId}
              projectSettings={`${projectBase}/settings`}
              projectSlug={projectSlug}
              source={shown?.slug ?? ''}
            />
          }
          onRetry={() => void query.refetch()}
          projectName={projectName}
          projectSettings={`${projectBase}/settings`}
          provider={provider}
        />
      ) : data && rows.length === 0 && !filtered ? (
        <StateCard
          actions={
            range !== '30d' && (
              <Button onClick={() => setRange('30d')} variant="outline">
                Show 30 days
              </Button>
            )
          }
          title={`No unresolved errors in the last ${RANGE_LABEL[range]}`}
        >
          {provider} is connected and answering.
        </StateCard>
      ) : (
        <>
          <AdminTable
            columns={columns}
            emptyMessage="No errors match these filters."
            getRowKey={(e) => `${e.environment ?? ''}:${e.id}`}
            loading={!data}
            rows={sort.sorted}
            skeletonRows={5}
          />
          <div className="text-secondary text-center text-xs" role="status">
            {!data
              ? `Reading from ${provider}`
              : data.truncated
                ? data.total
                  ? `First ${rows.length} of ${formatCount(data.total)} errors`
                  : `First ${rows.length} errors. There are more.`
                : `${sort.sorted.length} of ${rows.length} shown, last ${RANGE_LABEL[range]}`}
          </div>
        </>
      )}
    </div>
  )
}

/** The sort that the provider applies, from the `sort` and `dir` params. */
export function providerSort(
  params: URLSearchParams,
): Pick<ErrorListParams, 'direction' | 'sort'> {
  const sort = PROVIDER_SORTS.find((s) => s === params.get('sort'))
  return sort
    ? { direction: params.get('dir') === 'asc' ? 'asc' : 'desc', sort }
    : {}
}

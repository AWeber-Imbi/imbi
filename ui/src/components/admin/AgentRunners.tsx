import { type ReactNode } from 'react'

import { Link } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import { Search, Server } from 'lucide-react'

import { getEgressSyncStatus, listHarnessPools } from '@/api/endpoints'
import { ticketsPath } from '@/components/agents/agentsNav'
import { useNow } from '@/components/agents/useNow'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Card } from '@/components/ui/card'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Input } from '@/components/ui/input'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { Sk } from '@/components/ui/skeleton'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { StatusBadge, type StatusKind } from '@/components/ui/status-badge'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { IconTooltip } from '@/components/ui/tooltip'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAuth } from '@/hooks/useAuth'
import { useUrlSearch } from '@/hooks/useUrlParam'
import { formatRelativeDate } from '@/lib/formatDate'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import type { HarnessPool, HarnessRunner } from '@/types'

import { ColumnPicker, useHiddenColumns } from './ColumnPicker'

/** How often the runner list refreshes. */
const POLL_MS = 15_000

// The columns a user may hide; Runner always shows.
const OPTIONAL_COLUMNS: [string, string][] = [
  ['labels', 'Labels'],
  ['state', 'State'],
  ['chain', 'Chain'],
  ['egress', 'Egress'],
  ['heartbeat', 'Heartbeat'],
  ['age', 'Age'],
  ['version', 'Version'],
]

const FACET_KEYS = ['labels', 'state', 'version'] as const

const SORT = {
  age: (r: HarnessRunner) => -Date.parse(r.registered_at),
  heartbeat: (r: HarnessRunner) => Date.parse(r.last_heartbeat),
  runner: (r: HarnessRunner) => r.instance ?? r.id,
  state: (r: HarnessRunner) => r.state,
  version: (r: HarnessRunner) => r.image_version,
}

type SortKey = keyof typeof SORT

const STATE_KIND: Record<HarnessRunner['state'], StatusKind> = {
  busy: 'running',
  fenced: 'danger',
  idle: 'success',
  offline: 'neutral',
}

/**
 * The runner pools that serve the organization and their live runners
 * (ADR 0022). Read only. The Agents area shows the page to holders of
 * harness_pool:read and to platform administrators.
 */
export function AgentRunners() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const [search, setSearch] = useUrlSearch()
  const [hidden, setHidden] = useHiddenColumns('settings-runners')
  const pools = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listHarnessPools(orgSlug!, signal),
    queryKey: queryKeys.harnessPools(orgSlug ?? ''),
    refetchInterval: POLL_MS,
  })
  // The sync status is for platform administrators only.
  const isAdmin = useAuth().user?.is_admin === true
  const sync = useQuery({
    enabled: isAdmin,
    queryFn: ({ signal }) => getEgressSyncStatus(signal),
    queryKey: queryKeys.egressSyncStatus(),
    refetchInterval: POLL_MS,
  })

  if (!orgSlug) {
    return (
      <div className="text-tertiary py-8 text-center">
        Select an organization to see its runners.
      </div>
    )
  }

  // A failed refresh keeps the last data on the page, with a warning.
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center gap-3">
        <div className="relative max-w-md min-w-64 flex-1">
          <Search className="text-tertiary absolute top-1/2 left-3 size-4 -translate-y-1/2" />
          <Input
            aria-label="Search runners"
            className="pl-10"
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search runners..."
            value={search}
          />
        </div>
        {sync.data && (
          <span className="text-tertiary text-xs">
            Last egress sync:{' '}
            {sync.data.synced_at
              ? formatRelativeDate(sync.data.synced_at)
              : 'never'}
          </span>
        )}
        <div className="ml-auto">
          <ColumnPicker
            columns={OPTIONAL_COLUMNS}
            hidden={hidden}
            onChange={setHidden}
          />
        </div>
      </div>
      {pools.error && (
        <ErrorBanner
          error={pools.error}
          title={
            pools.data
              ? 'Failed to refresh runners; this is the last data'
              : 'Failed to load runners'
          }
        />
      )}
      {!pools.data ? (
        !pools.error && <PoolSkeleton />
      ) : pools.data.length === 0 ? (
        <p className="text-tertiary text-sm">
          No runner pool serves this organization.
        </p>
      ) : (
        pools.data.map((pool) => (
          <PoolCard
            hidden={hidden}
            key={pool.name}
            pool={pool}
            search={search}
          />
        ))
      )}
    </div>
  )
}

function ChainCell({ runner }: { runner: HarnessRunner }) {
  const chain = runner.chain
  if (!chain) {
    return (
      <span className="text-tertiary text-xs">
        {/* Only a busy runner holds a chain that can be hidden. */}
        {runner.state === 'busy' ? 'Another organization' : '—'}
      </span>
    )
  }
  const badge = chain.state !== 'running' && (
    <StatusBadge status={chain.state === 'stuck' ? 'danger' : 'warning'}>
      {chain.state}
    </StatusBadge>
  )
  return (
    <span className="flex flex-wrap items-center gap-2 text-xs">
      {chain.short_id && chain.organization_slug ? (
        <Link
          className="text-action font-mono hover:underline"
          to={ticketsPath(chain.organization_slug, chain.short_id)}
        >
          {chain.short_id}
        </Link>
      ) : (
        <span className="font-mono">{chain.root_task_id}</span>
      )}
      <span className="text-tertiary">attempt {chain.attempt}</span>
      {badge &&
        (chain.fence_error ? (
          <IconTooltip label={chain.fence_error}>{badge}</IconTooltip>
        ) : (
          badge
        ))}
    </span>
  )
}

function PoolCard({
  hidden,
  pool,
  search,
}: {
  hidden: string[]
  pool: HarnessPool
  search: string
}) {
  // Render again each second so the relative times stay current when a
  // poll returns unchanged data.
  useNow(true)
  const runners = pool.runners ?? []
  const { facet, matches } = useTableFacets(
    FACET_KEYS,
    (r: HarnessRunner, key) =>
      key === 'labels'
        ? r.labels
        : key === 'state'
          ? [r.state]
          : [r.image_version ?? ''],
    runners,
    hidden,
    `${pool.name}.`,
  )
  const q = search.trim().toLowerCase()
  const shown = runners.filter(
    (r) =>
      matches(r) &&
      [r.instance ?? r.id, ...r.labels, r.image_version ?? '']
        .join(' ')
        .toLowerCase()
        .includes(q),
  )
  const sort = useSort(shown, SORT, undefined, `${pool.name}.`)
  const header = (key: SortKey, label: string, control?: ReactNode) =>
    sortHeader(sort, key, label, control)
  const columns: AdminTableColumn<HarnessRunner>[] = [
    {
      ...header('runner', 'Runner'),
      render: (r) => (
        <span className="font-mono text-xs">
          {r.instance ?? r.id.slice(0, 8)}
        </span>
      ),
    },
    {
      header: headerWithFilter('Labels', facet('labels', 'Labels')),
      key: 'labels',
      render: (r) => (
        <span className="text-secondary text-xs">
          {r.labels.join(', ') || '—'}
        </span>
      ),
    },
    {
      ...header('state', 'State', facet('state', 'State')),
      render: (r) => (
        <StatusBadge status={STATE_KIND[r.state]}>{r.state}</StatusBadge>
      ),
    },
    {
      header: 'Chain',
      interactive: true,
      key: 'chain',
      render: (r) => <ChainCell runner={r} />,
    },
    {
      header: 'Egress',
      interactive: true,
      key: 'egress',
      render: (r) =>
        r.chain?.egress.length ? (
          <span className="flex flex-wrap gap-1">
            {r.chain.egress.map((grant) => (
              <IconTooltip key={grant.slug} label={grant.cidrs.join(', ')}>
                <Badge className="font-mono" variant="outline">
                  {grant.slug} g{grant.generation}
                </Badge>
              </IconTooltip>
            ))}
          </span>
        ) : (
          <span className="text-tertiary text-xs">—</span>
        ),
    },
    {
      ...header('heartbeat', 'Heartbeat'),
      render: (r) => (
        <span className="text-secondary text-xs whitespace-nowrap">
          {formatRelativeDate(r.last_heartbeat)}
        </span>
      ),
    },
    {
      ...header('age', 'Age'),
      render: (r) => (
        <span className="text-secondary text-xs whitespace-nowrap">
          <RelativeTime value={r.registered_at} variant="narrow" />
        </span>
      ),
    },
    {
      ...header(
        'version',
        'Version',
        facet('version', 'Version', (v) => v || 'None'),
      ),
      render: (r) => (
        <span className="text-secondary font-mono text-xs">
          {r.image_version ?? '—'}
        </span>
      ),
    },
  ]
  return (
    <Card className="overflow-hidden p-0">
      <div className="border-tertiary flex flex-wrap items-center gap-3 border-b px-5 py-3.5">
        <span className="bg-secondary text-secondary flex size-7 items-center justify-center rounded-md">
          <Server className="size-3.75" />
        </span>
        <div className="flex flex-col gap-0.5">
          <span className="text-[15px] font-semibold">{pool.name}</span>
          <span className="text-secondary font-mono text-xs">
            {plural(runners.length, { one: '# runner', other: '# runners' })} ·{' '}
            {pool.organizations.length
              ? pool.organizations.join(', ')
              : 'all organizations'}
          </span>
        </div>
        <div className="ml-auto flex flex-wrap gap-1">
          {pool.exclusive && (
            <IconTooltip label="Only agents that require at least one label, all of them in this pool">
              <Badge variant="neutral">exclusive</Badge>
            </IconTooltip>
          )}
          {pool.labels.map((label) => (
            <Badge key={label} variant="outline">
              {label}
            </Badge>
          ))}
        </div>
      </div>
      {runners.length === 0 ? (
        <p className="text-tertiary px-5 py-4 text-sm">No live runners.</p>
      ) : (
        <div className="p-3">
          <AdminTable
            columns={columns}
            emptyMessage="No runners match."
            getRowKey={(r) => r.id}
            hiddenColumns={hidden}
            rows={sort.sorted}
          />
        </div>
      )}
    </Card>
  )
}

/** A pool card while the pools load. */
function PoolSkeleton() {
  return (
    <Card aria-busy className="overflow-hidden p-0">
      <div className="border-tertiary flex items-center gap-3 border-b px-5 py-3.5">
        <Sk h={28} r={6} w={28} />
        <div className="flex flex-col gap-1.5">
          <Sk h={15} w={120} />
          <Sk h={11} w={180} />
        </div>
      </div>
      {[0, 1, 2].map((i) => (
        <div className="flex gap-6 px-5 py-3" key={i}>
          <Sk h={12} w={110} />
          <Sk h={12} w={70} />
          <Sk h={18} r={9999} w={50} />
          <Sk className="ml-auto" h={12} w={90} />
        </div>
      ))}
    </Card>
  )
}

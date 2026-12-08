import { type ReactNode, useState } from 'react'

import { Link, useParams } from 'react-router-dom'

import { GitBranch, Plus } from 'lucide-react'

import { AdminSection } from '@/components/admin/AdminSection'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { useAgentList } from '@/components/agents/agentQueries'
import { agentsPath } from '@/components/agents/agentsNav'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'

import { ProjectRunDetail } from './ProjectRunDetail'
import { StartSwarmRunDialog } from './StartSwarmRunDialog'
import { SwarmDetail, SwarmStateBadge } from './SwarmDetail'
import { SwarmEditor } from './SwarmEditor'
import { useSwarms } from './swarmQueries'
import { SwarmRunDetail } from './SwarmRunDetail'
import type { Swarm } from './types'

type SwarmState = 'active' | 'draft' | 'update'

/**
 * Agents > Swarms (ADR 0029). The URL picks the view: `/agents/swarms`
 * (list), `/agents/swarms/<slug>` (one swarm and its runs),
 * `/agents/swarms/<slug>/runs/<run id>` (one run), and
 * `/agents/swarms/<slug>/runs/<run id>/<project run id>`, and the editor
 * at `/agents/swarms/new` and `/agents/swarms/<slug>/edit`.
 */
export function SwarmsManagement() {
  const { action, item, slug, tab } = useParams<{
    action?: string
    item?: string
    slug?: string
    tab?: string
  }>()
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  if (!orgSlug) {
    return slug ? (
      <div className="text-tertiary p-8 text-center">
        Select an organization to see swarms.
      </div>
    ) : (
      <ZonePage>
        <div className="text-tertiary text-center">
          Select an organization to see swarms.
        </div>
      </ZonePage>
    )
  }
  if (slug === 'new' || (slug && action === 'edit')) {
    const editing = slug === 'new' ? null : slug
    return (
      <SwarmEditor
        key={`${orgSlug}/${editing ?? ''}`}
        orgSlug={orgSlug}
        slug={editing}
      />
    )
  }
  // The keys clear a pending confirmation when the URL moves to
  // another run.
  if (slug && action === 'runs' && tab && item) {
    return (
      <ProjectRunDetail
        key={`${orgSlug}/${slug}/${tab}/${item}`}
        orgSlug={orgSlug}
        projectRunId={item}
        runId={tab}
        slug={slug}
      />
    )
  }
  if (slug && action === 'runs' && tab) {
    return (
      <SwarmRunDetail
        key={`${orgSlug}/${slug}/${tab}`}
        orgSlug={orgSlug}
        runId={tab}
        slug={slug}
      />
    )
  }
  if (slug) return <SwarmDetail key={slug} orgSlug={orgSlug} slug={slug} />
  return <SwarmList orgSlug={orgSlug} />
}

function SwarmList({ orgSlug }: { orgSlug: string }) {
  const canRun = useHasPermission('swarm:run', orgSlug)
  const canWrite = useHasPermission('swarm:write', orgSlug)
  const list = useSwarms(orgSlug)
  // Without agent:read the list is not loaded and the column shows —.
  const agents = useAgentList(orgSlug)
  const agentName = (id: string) =>
    agents.data?.find((a) => a.id === id)?.name ?? null
  const [search, setSearch] = useState('')
  const [state, setState] = useState<'all' | SwarmState>('all')
  const [running, setRunning] = useState<null | Swarm>(null)
  const [hidden, setHidden] = useHiddenColumns('swarms')
  const swarms = list.data ?? []
  const { facet, matches } = useTableFacets(FACETS, facetValues, swarms)
  const q = search.trim().toLowerCase()
  // The state counts take the search and the header filters.
  const filtered = swarms.filter(
    (s) =>
      (!q ||
        `${s.name} ${s.description} ${s.slug}`.toLowerCase().includes(q)) &&
      matches(s),
  )
  const rows = filtered.filter(
    (s) => state === 'all' || swarmState(s) === state,
  )
  // ponytail: new accessors each render re-sort each render; the list
  // is short.
  const sortKeys = {
    agent: (s: Swarm) => agentName(s.agent_id),
    name: (s: Swarm) => s.name,
    origin: (s: Swarm) => originLabel(s.origin),
    state: (s: Swarm) => STATES[swarmState(s)],
    team: (s: Swarm) => s.owner_team?.name,
  }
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
  const teamNames = Object.fromEntries(
    swarms.map((s) => [s.owner_team?.slug ?? '', s.owner_team?.name ?? '']),
  )

  return (
    <ZonePage
      actions={
        canWrite && (
          <Button asChild>
            <Link to={agentsPath('swarms', 'new')}>
              <Plus className="mr-2 size-4" />
              New swarm
            </Link>
          </Button>
        )
      }
    >
      <AdminSection
        error={list.error}
        errorTitle="Failed to load swarms"
        headerActions={
          <ColumnPicker
            columns={OPTIONAL_COLUMNS}
            hidden={hidden}
            onChange={setHidden}
          />
        }
        headerExtras={
          <>
            <SegmentedControl
              ariaLabel="State"
              onValueChange={(v) => setState(v as 'all' | SwarmState)}
              value={state}
            >
              <SegmentedControlItem value="all">
                All<span className="font-medium">{filtered.length}</span>
              </SegmentedControlItem>
              {STATE_ORDER.map((k) => (
                <SegmentedControlItem key={k} value={k}>
                  {STATES[k]}
                  <span className="font-medium">
                    {filtered.filter((s) => swarmState(s) === k).length}
                  </span>
                </SegmentedControlItem>
              ))}
            </SegmentedControl>
          </>
        }
        onSearchChange={setSearch}
        search={search}
        searchPlaceholder="Search swarms"
      >
        <AdminTable
          actions={(s) =>
            canRun &&
            (s.active_version !== null || s.draft_version !== null) ? (
              <Button onClick={() => setRunning(s)} size="sm" variant="outline">
                Run
              </Button>
            ) : null
          }
          columns={(
            [
              {
                ...header('name', 'Name'),
                render: (s) => (
                  <div className="flex min-w-0 flex-col">
                    <span className="text-sm font-medium">{s.name}</span>
                    {s.description && (
                      <span className="text-tertiary max-w-90 truncate text-xs">
                        {s.description}
                      </span>
                    )}
                  </div>
                ),
              },
              {
                ...header(
                  'origin',
                  'Origin',
                  facet('origin', 'Origin', originLabel),
                ),
                render: (s) =>
                  s.origin === 'imbi' ? (
                    <span className="text-sm">Imbi</span>
                  ) : (
                    <span className="flex items-center gap-1.5 text-sm">
                      <GitBranch className="text-tertiary size-3.5" />
                      {s.origin}
                    </span>
                  ),
              },
              {
                ...header(
                  'team',
                  'Owner team',
                  facet('team', 'Owner team', (t) => teamNames[t]),
                ),
                render: (s) => (
                  <span className="text-sm">{s.owner_team?.name ?? '—'}</span>
                ),
              },
              {
                ...header(
                  'agent',
                  'Agent',
                  facet(
                    'agent',
                    'Agent',
                    (id) =>
                      agentName(id) ?? (agents.data ? 'Agent removed' : id),
                  ),
                ),
                render: (s) => {
                  const name = agentName(s.agent_id)
                  return name ? (
                    <span className="text-sm">{name}</span>
                  ) : (
                    <span className="text-warning text-sm">
                      {agents.data ? 'Agent removed' : '—'}
                    </span>
                  )
                },
              },
              {
                ...header(
                  'state',
                  'State',
                  facet('state', 'State', (k) => STATES[k as SwarmState]),
                ),
                render: (s) => <SwarmStateBadge swarm={s} />,
              },
            ] satisfies AdminTableColumn<Swarm>[]
          ).filter((c) => !hidden.includes(c.key))}
          emptyMessage={
            list.data?.length
              ? 'No swarms match the filters.'
              : 'No swarms yet. A source or the editor adds them.'
          }
          getRowHref={(s) => agentsPath('swarms', s.slug)}
          getRowKey={(s) => s.slug}
          getRowLabel={(s) => s.name}
          loading={list.isLoading}
          rows={sort.sorted}
        />
      </AdminSection>
      {running && (
        <StartSwarmRunDialog
          onClose={() => setRunning(null)}
          orgSlug={orgSlug}
          runInProgress={false}
          swarm={running}
        />
      )}
    </ZonePage>
  )
}

/** The state labels. */
const STATES: Record<SwarmState, string> = {
  active: 'Active',
  draft: 'Draft',
  update: 'New version',
}
const STATE_ORDER: SwarmState[] = ['active', 'update', 'draft']

function originLabel(origin: string) {
  return origin === 'imbi' ? 'Imbi' : origin
}

/** The state SwarmStateBadge shows. */
function swarmState({
  active_version: active,
  draft_version: draft,
}: Swarm): SwarmState {
  if (active === null) return 'draft'
  if (draft !== null && draft > active) return 'update'
  return 'active'
}

const FACETS = ['agent', 'origin', 'state', 'team'] as const

// The columns the user can hide; Name always shows.
const OPTIONAL_COLUMNS: [string, string][] = [
  ['origin', 'Origin'],
  ['team', 'Owner team'],
  ['agent', 'Agent'],
  ['state', 'State'],
]

function facetValues(s: Swarm, key: (typeof FACETS)[number]): string[] {
  if (key === 'agent') return [s.agent_id]
  if (key === 'origin') return [s.origin]
  if (key === 'state') return [swarmState(s)]
  return s.owner_team ? [s.owner_team.slug] : []
}

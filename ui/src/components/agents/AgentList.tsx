import { useState } from 'react'

import { Bot } from 'lucide-react'

import { starAgent, unstarAgent } from '@/api/endpoints'
import { AdminSection } from '@/components/admin/AdminSection'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { TagChips } from '@/components/tags/TagChip'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { ListStar } from '@/components/ui/ListStar'
import {
  headerWithFilter as header,
  useTableFacets,
  useTableSort,
} from '@/components/ui/table-controls'
import { UserIdentity } from '@/components/ui/user-identity'
import { useServiceAccountAgents } from '@/hooks/useServiceAccountAgents'
import { useUserDisplayNames } from '@/hooks/useUserDisplayNames'
import { useIcon } from '@/lib/icons'
import { queryKeys } from '@/lib/queryKeys'
import { starredFacet, starredFirst, starredLabel } from '@/lib/stars'
import type { Agent } from '@/types'

import { formatMoney } from './agentDraft'
import { useAgentUsage } from './agentQueries'
import { agentsPath } from './agentsNav'
import { AgentStatusBadge } from './AgentStatusBadge'
import { formatCount } from './agentUsage'

interface AgentListProps {
  agents: Agent[]
  error: unknown
  loading: boolean
  orgSlug: string
}

const FACET_KEYS = ['author', 'starred', 'status', 'tag', 'team'] as const
type FacetKey = (typeof FACET_KEYS)[number]
type SortKey = 'author' | 'name' | 'tags' | 'team' | UsageKey
type Usage = { cost: number; runs: number }
// One accessor per usage column, shared by the cell and the sort.
const USAGE_METRICS = {
  avg: [(u: Usage) => (u.runs > 0 ? u.cost / u.runs : null), formatMoney],
  cost: [(u: Usage) => u.cost, formatMoney],
  runs: [(u: Usage) => u.runs, formatCount],
} as const
type UsageKey = keyof typeof USAGE_METRICS

// The columns the user can hide; Name always shows.
const OPTIONAL_COLUMNS: [string, string][] = [
  ['team', 'Owner team'],
  ['author', 'Author'],
  ['runs', 'Runs 30d'],
  ['cost', 'Cost 30d'],
  ['avg', 'Avg / run'],
  ['tags', 'Tags'],
  ['status', 'Status'],
]

export function AgentList({ agents, error, loading, orgSlug }: AgentListProps) {
  const [search, setSearch] = useState('')
  const [hidden, setHidden] = useHiddenColumns('agents')
  const { data: usage } = useAgentUsage(orgSlug)
  const { displayNames } = useUserDisplayNames()
  const serviceAccounts = useServiceAccountAgents()
  const nameOf = (principal: string) =>
    serviceAccounts.get(principal)?.name ??
    displayNames.get(principal) ??
    principal
  const authorName = (a: Agent) => (a.created_by ? nameOf(a.created_by) : '')
  const usageOf = (a: Agent) => {
    if (!usage) return null
    const row = usage.agents.find((u) => u.agent_id === a.id)
    return { cost: Number(row?.cost ?? 0), runs: row?.tasks ?? 0 }
  }
  const sortValue = (a: Agent, key: SortKey): number | string => {
    if (key === 'name') return a.name
    if (key === 'author') return authorName(a)
    if (key === 'team') return a.team?.name ?? ''
    if (key === 'tags')
      return a.tags
        .map((t) => t.name)
        .sort()
        .join(' ')
    const u = usageOf(a)
    return (u && USAGE_METRICS[key][0](u)) ?? 0
  }
  const { sortButton, sorted } = useTableSort(sortValue)
  const { facet, matches } = useTableFacets(FACET_KEYS, facetValues, agents)
  const usageColumn = (key: UsageKey, header: string) => ({
    cellAlign: 'right' as const,
    header: sortButton(key, header),
    headerAlign: 'right' as const,
    key,
    render: (a: Agent) => {
      const u = usageOf(a)
      const [metric, format] = USAGE_METRICS[key]
      const v = u && metric(u)
      return (
        <span className="text-secondary font-mono text-sm tabular-nums">
          {v == null ? '—' : format(v)}
        </span>
      )
    },
  })

  const q = search.trim().toLowerCase()
  const rows = agents.filter(
    (a) =>
      (!q ||
        [a.name, a.description ?? '', a.team?.name ?? '', authorName(a)]
          .concat(a.tags.map((t) => t.name))
          .join(' ')
          .toLowerCase()
          .includes(q)) &&
      matches(a),
  )

  const teamNames = Object.fromEntries(
    agents.flatMap((a) => (a.team ? [[a.team.slug, a.team.name]] : [])),
  )
  const tagNames = Object.fromEntries(
    agents.flatMap((a) => a.tags.map((t) => [t.slug, t.name])),
  )

  return (
    <AdminSection
      error={error}
      errorTitle="Failed to load agents"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onSearchChange={setSearch}
      search={search}
      searchPlaceholder="Search agents, teams, authors, tags…"
    >
      <AdminTable
        columns={(
          [
            {
              header: header(
                sortButton('name', 'Name'),
                facet('starred', 'Starred', starredLabel),
              ),
              key: 'name',
              render: (a) => <AgentNameCell agent={a} orgSlug={orgSlug} />,
            },
            {
              header: header(
                sortButton('team', 'Owner team'),
                facet('team', 'Owner team', (s) => teamNames[s]),
              ),
              key: 'team',
              render: (a) => (
                <span className="text-secondary text-sm">
                  {a.team?.name ?? '—'}
                </span>
              ),
            },
            {
              header: header(
                sortButton('author', 'Author'),
                facet('author', 'Author', nameOf),
              ),
              // The profile link stacks above the row link.
              interactive: true,
              key: 'author',
              render: (a) =>
                a.created_by ? (
                  <UserIdentity
                    displayNames={displayNames}
                    email={a.created_by}
                    size="small"
                  />
                ) : (
                  <span className="text-tertiary text-sm">—</span>
                ),
            },
            usageColumn('runs', 'Runs 30d'),
            usageColumn('cost', 'Cost 30d'),
            usageColumn('avg', 'Avg / run'),
            {
              header: header(
                sortButton('tags', 'Tags'),
                facet('tag', 'Tags', (s) => tagNames[s]),
              ),
              key: 'tags',
              render: (a) => <TagChips tags={a.tags} />,
            },
            {
              header: header(
                'Status',
                facet('status', 'Status', (s) =>
                  s === 'enabled' ? 'Enabled' : 'Disabled',
                ),
              ),
              key: 'status',
              render: (a) => <AgentStatusBadge enabled={a.enabled} />,
            },
          ] satisfies AdminTableColumn<Agent>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          agents.length === 0
            ? 'No agents yet.'
            : 'No agents match that search.'
        }
        getRowHref={(a) => agentsPath('manage', a.slug)}
        getRowKey={(a) => a.slug}
        getRowLabel={(a) => a.name}
        loading={loading}
        rows={starredFirst(sorted(rows))}
      />
    </AdminSection>
  )
}

function AgentNameCell({ agent, orgSlug }: { agent: Agent; orgSlug: string }) {
  const Icon = useIcon(agent.icon, Bot)
  return (
    <div className="flex items-center gap-3">
      <Icon className="text-secondary size-4 shrink-0" />
      <div className="flex min-w-0 flex-col">
        <div className="flex items-center gap-1.5">
          <span className="text-sm font-medium whitespace-nowrap">
            {agent.name}
          </span>
          <ListStar
            idKey="slug"
            queryKey={queryKeys.agents(orgSlug)}
            row={agent}
            star={(slug) => starAgent(orgSlug, slug)}
            unstar={(slug) => unstarAgent(orgSlug, slug)}
          />
        </div>
        {agent.description && (
          <span className="text-tertiary max-w-65 truncate text-xs">
            {agent.description}
          </span>
        )}
      </div>
    </div>
  )
}

function facetValues(agent: Agent, key: FacetKey): string[] {
  if (key === 'starred') return starredFacet(agent)
  if (key === 'author') return agent.created_by ? [agent.created_by] : []
  if (key === 'team') return agent.team ? [agent.team.slug] : []
  if (key === 'tag') return agent.tags.map((t) => t.slug)
  return [agent.enabled ? 'enabled' : 'disabled']
}

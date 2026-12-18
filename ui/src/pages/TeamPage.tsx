import { useMemo } from 'react'

import { Link, Navigate, useParams } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'

import { getProjectsSlim } from '@/api/endpoints'
import type { PullRequestCounts } from '@/api/pullRequestCounts'
import { AdminSection } from '@/components/admin/AdminSection'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { useAgentUsage } from '@/components/agents/agentQueries'
import { agentsPath, ticketsPath } from '@/components/agents/agentsNav'
import { AgentStatusBadge } from '@/components/agents/AgentStatusBadge'
import { matches as textMatches } from '@/components/agents/taskSearch'
import { TicketBoard } from '@/components/agents/TicketBoard'
import { TeamShares } from '@/components/initiatives/TeamShares'
import { MemoryPanel } from '@/components/memory/MemoryPanel'
import { teamPath, Trend } from '@/components/teams/parts'
import {
  type TeamStats,
  useTeamMembers,
  useTeamStats,
} from '@/components/teams/teamData'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { ScoreBadge } from '@/components/ui/score-badge'
import { Sk } from '@/components/ui/skeleton'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { useTableFacets } from '@/components/ui/table-controls'
import { PageTabs, ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useUrlSearch } from '@/hooks/useUrlParam'
import { settingsPath } from '@/lib/nav'
import { projectPath } from '@/lib/project-path'
import { queryKeys } from '@/lib/queryKeys'
import { starredFirst } from '@/lib/stars'
import type { Agent } from '@/types'

const TABS = [
  'overview',
  'board',
  'agents',
  'members',
  'projects',
  'memory',
] as const
type Tab = (typeof TABS)[number]

/**
 * Catalog › Teams › a team: its health and work, and its projects,
 * members and agents, and the board of its tickets.
 */
// fallow-ignore-next-line complexity
export function TeamPage() {
  const { slug = '', tab = 'overview' } = useParams<{
    slug: string
    tab?: string
  }>()
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const canManage = useHasPermission('team:update', orgSlug)
  const canWriteMemory = useHasPermission('memory:write', orgSlug)
  const { agents, error, isLoading, prCounts, stats, teams } = useTeamStats(
    orgSlug,
    slug,
  )
  const projectsQuery = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => getProjectsSlim(orgSlug, signal),
    queryKey: queryKeys.projectsSlim(orgSlug),
  })
  const members = useTeamMembers(orgSlug, slug)
  const team = teams.find((t) => t.slug === slug)
  const s = stats.get(slug)

  if (!(TABS as readonly string[]).includes(tab)) {
    return <Navigate replace to={teamPath(slug)} />
  }
  if (error) return <ErrorBanner error={error} title="Failed to load teams" />
  if (!isLoading && !team) return <Navigate replace to="/teams" />

  const projects = (projectsQuery.data ?? [])
    .filter((p) => p.team.slug === slug && !p.archived)
    .sort((a, b) => a.name.localeCompare(b.name))
  const teamAgents = agents.filter((a) => a.team?.slug === slug)
  const tabs = [
    { id: 'overview', label: 'Overview', path: teamPath(slug) },
    {
      gate: { anyPermission: ['ticket:read'] },
      id: 'board',
      label: 'Board',
      path: teamPath(slug, 'board'),
    },
    {
      id: 'agents',
      label: `Agents ${teamAgents.length}`,
      path: teamPath(slug, 'agents'),
    },
    {
      id: 'members',
      label: `Members ${members.data?.length ?? s?.members ?? ''}`,
      path: teamPath(slug, 'members'),
    },
    {
      id: 'projects',
      label: `Projects ${projects.length}`,
      path: teamPath(slug, 'projects'),
    },
    {
      gate: { anyPermission: ['memory:read'] },
      id: 'memory',
      label: 'Memory',
      path: teamPath(slug, 'memory'),
    },
  ]
  const current = tab as Tab
  return (
    <ZonePage
      actions={
        <>
          <Button asChild size="sm" variant="outline">
            <Link
              to={`${ticketsPath(orgSlug)}?team=${encodeURIComponent(slug)}`}
            >
              Show in Tickets
            </Link>
          </Button>
          {canManage && (
            <Button asChild size="sm" variant="outline">
              <Link to={settingsPath('teams', slug)}>Settings</Link>
            </Button>
          )}
        </>
      }
      entity={team?.name ?? slug}
      loading={isLoading || !team}
      note={team?.description ?? undefined}
    >
      {isLoading || !team ? (
        <TeamPageSkeleton />
      ) : (
        <>
          <Stats stats={s} />
          <PageTabs active={current} tabs={tabs} />
          {current === 'memory' && (
            <MemoryPanel
              canEdit={canWriteMemory}
              folder={`teams/${slug}/`}
              key={`${orgSlug}/${slug}`}
              orgSlug={orgSlug}
            />
          )}
          {current === 'board' && (
            <TicketBoard
              filter={{ team: [slug] }}
              key={`${orgSlug}/${slug}`}
              orgSlug={orgSlug}
            />
          )}
          {(current === 'overview' || current === 'projects') &&
            (projectsQuery.error ? (
              <ErrorBanner
                error={projectsQuery.error}
                title="Failed to load projects"
              />
            ) : (
              <ProjectsTable
                counts={prCounts}
                full={current === 'projects'}
                loading={projectsQuery.isLoading}
                projects={projects}
              />
            ))}
          {current === 'overview' && (
            <TeamShares orgSlug={orgSlug} team={slug} />
          )}
          <div
            className={
              current === 'overview' ? 'mt-6 grid gap-6 md:grid-cols-2' : ''
            }
          >
            {(current === 'overview' || current === 'members') && (
              <MembersList
                error={members.error}
                full={current === 'members'}
                members={members.data}
              />
            )}
            {(current === 'overview' || current === 'agents') && (
              <AgentsList
                agents={teamAgents}
                full={current === 'agents'}
                orgSlug={orgSlug}
              />
            )}
          </div>
        </>
      )}
    </ZonePage>
  )
}

/**
 * A list of the team page. On its own tab it has a search and the
 * Columns cog; on Overview it is a titled card.
 */
function Frame({
  children,
  count,
  full,
  hidden,
  name,
  onHide,
  optional,
  search,
  setSearch,
}: {
  children: React.ReactNode
  count: number | undefined
  full: boolean
  hidden: string[]
  name: string
  onHide: (hidden: string[]) => void
  optional: [string, string][]
  search: string
  setSearch: (search: string) => void
}) {
  if (!full)
    return (
      <Section count={count} title={name}>
        {children}
      </Section>
    )
  return (
    <AdminSection
      errorTitle={`Failed to load ${name.toLowerCase()}`}
      headerActions={
        <ColumnPicker columns={optional} hidden={hidden} onChange={onHide} />
      }
      onSearchChange={setSearch}
      search={search}
      searchPlaceholder={`Search ${name.toLowerCase()}`}
    >
      {children}
    </AdminSection>
  )
}

const AGENT_COLUMNS: [string, string][] = [
  ['runs', 'Runs 30d'],
  ['status', 'Status'],
]
const AGENT_FACETS = ['status'] as const

type Member = { display_name: string; email: string }

function AgentsList({
  agents,
  full,
  orgSlug,
}: {
  agents: Agent[]
  full: boolean
  orgSlug: string
}) {
  const usage = useAgentUsage(orgSlug)
  const runs = useMemo(
    () => new Map((usage.data?.agents ?? []).map((a) => [a.agent_id, a.tasks])),
    [usage.data],
  )
  // Overview shows three lists: each keeps its own params.
  const scope = full ? '' : 'agents.'
  const [search, setSearch] = useUrlSearch(`${scope}q`)
  const [hidden, setHidden] = useHiddenColumns('team-agents')
  const { facet, matches } = useTableFacets(
    AGENT_FACETS,
    (a: Agent) => [a.enabled ? 'enabled' : 'disabled'],
    agents,
    hidden,
    scope,
  )
  const rows = agents.filter(
    (a) => textMatches(`${a.name} ${a.slug}`, search) && matches(a),
  )
  const sortKeys = useMemo(
    () => ({
      name: (a: Agent) => a.name,
      runs: (a: Agent) => (a.id ? (runs.get(a.id) ?? 0) : 0),
      status: (a: Agent) => (a.enabled ? 'Enabled' : 'Disabled'),
    }),
    [runs],
  )
  const sort = useSort(rows, sortKeys, { dir: 'asc', key: 'name' }, scope)
  return (
    <Frame
      count={agents.length}
      full={full}
      hidden={hidden}
      name="Agents"
      onHide={setHidden}
      optional={AGENT_COLUMNS}
      search={search}
      setSearch={setSearch}
    >
      <AdminTable
        columns={
          [
            {
              ...sortHeader(sort, 'name', 'Agent'),
              render: (a) => (
                <span className="text-primary font-medium">{a.name}</span>
              ),
            },
            {
              ...sortHeader(sort, 'runs', 'Runs 30d'),
              cellAlign: 'right',
              render: (a) => (
                <span className="text-secondary font-mono tabular-nums">
                  {(a.id && runs.get(a.id)) || 0}
                </span>
              ),
            },
            {
              ...sortHeader(
                sort,
                'status',
                'Status',
                facet('status', 'Status', (s) =>
                  s === 'enabled' ? 'Enabled' : 'Disabled',
                ),
              ),
              render: (a) => <AgentStatusBadge enabled={a.enabled} />,
            },
          ] satisfies AdminTableColumn<Agent>[]
        }
        embedded={!full}
        emptyMessage={
          agents.length === 0
            ? 'No agents belong to this team.'
            : 'No agents match this search.'
        }
        getRowHref={(a) => agentsPath('manage', a.slug)}
        getRowKey={(a) => a.slug}
        getRowLabel={(a) => a.name}
        hiddenColumns={hidden}
        rows={starredFirst(sort.sorted)}
      />
    </Frame>
  )
}

const MEMBER_COLUMNS: [string, string][] = [['email', 'Email']]
const MEMBER_SORT = {
  email: (m: Member) => m.email,
  name: (m: Member) => m.display_name,
}

type Project = Awaited<ReturnType<typeof getProjectsSlim>>[number]

function MembersList({
  error,
  full,
  members,
}: {
  error: Error | null
  full: boolean
  members: Member[] | undefined
}) {
  // Overview shows three lists: each keeps its own params.
  const scope = full ? '' : 'members.'
  const [search, setSearch] = useUrlSearch(`${scope}q`)
  const [hidden, setHidden] = useHiddenColumns('team-members')
  const rows = (members ?? []).filter((m) =>
    textMatches(`${m.display_name} ${m.email}`, search),
  )
  const sort = useSort(rows, MEMBER_SORT, { dir: 'asc', key: 'name' }, scope)
  if (error) return <ErrorBanner error={error} title="Failed to load members" />
  return (
    <Frame
      count={members?.length}
      full={full}
      hidden={hidden}
      name="Members"
      onHide={setHidden}
      optional={MEMBER_COLUMNS}
      search={search}
      setSearch={setSearch}
    >
      <AdminTable
        columns={
          [
            {
              ...sortHeader(sort, 'name', 'Name'),
              render: (m) => (
                <span className="text-primary">{m.display_name}</span>
              ),
            },
            {
              ...sortHeader(sort, 'email', 'Email'),
              render: (m) => (
                <span className="text-tertiary text-xs">{m.email}</span>
              ),
            },
          ] satisfies AdminTableColumn<Member>[]
        }
        embedded={!full}
        emptyMessage={
          members?.length === 0
            ? 'This team has no members.'
            : 'No members match this search.'
        }
        getRowHref={(m) => `/users/${encodeURIComponent(m.email)}`}
        getRowKey={(m) => m.email}
        getRowLabel={(m) => m.display_name}
        hiddenColumns={hidden}
        loading={members === undefined}
        rows={sort.sorted}
      />
    </Frame>
  )
}

const PROJECT_COLUMNS: [string, string][] = [
  ['type', 'Type'],
  ['score', 'Score'],
  ['production', 'Production'],
  ['unshipped', 'Unshipped'],
]
const PROJECT_FACETS = ['type'] as const

function ProjectsTable({
  counts,
  full,
  loading,
  projects,
}: {
  counts: PullRequestCounts | undefined
  full: boolean
  loading: boolean
  projects: Project[]
}) {
  // Overview shows three lists: each keeps its own params.
  const scope = full ? '' : 'projects.'
  const [search, setSearch] = useUrlSearch(`${scope}q`)
  const [hidden, setHidden] = useHiddenColumns('team-projects')
  const { facet, matches } = useTableFacets(
    PROJECT_FACETS,
    (p: Project) => p.project_types.map((t) => t.slug),
    projects,
    hidden,
    scope,
  )
  const typeNames = Object.fromEntries(
    projects.flatMap((p) => p.project_types.map((t) => [t.slug, t.name])),
  )
  const sortKeys = useMemo(() => {
    const terminals = counts?.environments ?? []
    const unshipped = new Map(
      (counts?.projects ?? []).map((c) => [c.project_id, c.unshipped]),
    )
    const release = (p: Project) => {
      const env = terminals.find((t) => p.current_releases?.[t])
      const r = env ? p.current_releases[env] : undefined
      return r ? (r.tag ?? r.committish) : null
    }
    return {
      name: (p: Project) => p.name,
      production: release,
      score: (p: Project) => p.score,
      type: (p: Project) => p.project_types.map((t) => t.name).join(', '),
      unshipped: (p: Project) => unshipped.get(p.id) ?? 0,
    }
  }, [counts])
  const rows = projects.filter(
    (p) => textMatches(`${p.name} ${p.slug}`, search) && matches(p),
  )
  const sort = useSort(rows, sortKeys, { dir: 'asc', key: 'name' }, scope)
  return (
    <Frame
      count={loading ? undefined : projects.length}
      full={full}
      hidden={hidden}
      name="Projects"
      onHide={setHidden}
      optional={PROJECT_COLUMNS}
      search={search}
      setSearch={setSearch}
    >
      <AdminTable
        columns={
          [
            {
              ...sortHeader(sort, 'name', 'Project'),
              render: (p) => (
                <span className="text-primary font-medium">{p.name}</span>
              ),
            },
            {
              ...sortHeader(
                sort,
                'type',
                'Type',
                facet('type', 'Type', (t) => typeNames[t] ?? t),
              ),
              render: (p) => (
                <span className="text-secondary">{sortKeys.type(p)}</span>
              ),
            },
            {
              ...sortHeader(sort, 'score', 'Score'),
              cellAlign: 'right',
              render: (p) => <ScoreBadge score={p.score} />,
            },
            {
              ...sortHeader(sort, 'production', 'Production'),
              render: (p) => (
                <span className="text-secondary font-mono text-xs">
                  {sortKeys.production(p) ?? '—'}
                </span>
              ),
            },
            {
              ...sortHeader(sort, 'unshipped', 'Unshipped'),
              cellAlign: 'right',
              render: (p) => (
                <span className="text-secondary font-mono tabular-nums">
                  {sortKeys.unshipped(p)}
                </span>
              ),
            },
          ] satisfies AdminTableColumn<Project>[]
        }
        embedded={!full}
        emptyMessage={
          projects.length === 0
            ? 'This team owns no projects.'
            : 'No projects match this search.'
        }
        getRowHref={(p) => projectPath(p)}
        getRowKey={(p) => p.id}
        getRowLabel={(p) => p.name}
        hiddenColumns={hidden}
        loading={loading}
        rows={starredFirst(sort.sorted)}
      />
    </Frame>
  )
}

function Section({
  children,
  count,
  title,
}: {
  children: React.ReactNode
  count?: number
  title: string
}) {
  return (
    <section className="border-tertiary bg-primary overflow-hidden rounded-lg border">
      <h2 className="border-tertiary text-primary border-b px-4 py-3 text-sm font-medium">
        {title}
        {count !== undefined && (
          <span className="text-tertiary ml-2 font-normal">{count}</span>
        )}
      </h2>
      {children}
    </section>
  )
}

function Stat({
  label,
  sub,
  value,
}: {
  label: string
  sub?: React.ReactNode
  value: null | number | undefined
}) {
  return (
    <div className="border-tertiary bg-primary rounded-lg border p-4">
      <div className="text-overline text-tertiary tracking-wide uppercase">
        {label}
      </div>
      <div className="text-primary mt-2 font-mono text-2xl tabular-nums">
        {value ?? '—'}
      </div>
      {sub && <div className="text-tertiary mt-1 text-xs">{sub}</div>}
    </div>
  )
}

function Stats({ stats: s }: { stats: TeamStats | undefined }) {
  return (
    <div className="mb-6 grid grid-cols-2 gap-4 md:grid-cols-4">
      <Stat
        label="Score"
        sub={
          s?.trend != null && (
            <>
              <Trend value={s.trend} /> in 30 days
            </>
          )
        }
        value={s?.score == null ? null : Math.round(s.score)}
      />
      <Stat
        label="Open tickets"
        sub={s?.waiting != null && `${s.waiting} wait on a person`}
        value={s?.openTickets}
      />
      <Stat label="Open pull requests" value={s?.openPrs} />
      <Stat label="Unshipped merges" value={s?.unshipped} />
    </div>
  )
}

/** The stat cards, the tabs and the Projects card, while the team loads. */
function TeamPageSkeleton() {
  return (
    <div aria-busy>
      <div className="mb-6 grid grid-cols-2 gap-4 md:grid-cols-4">
        {Array.from({ length: 4 }, (_, i) => (
          <div
            className="border-tertiary bg-primary rounded-lg border p-4"
            key={i}
          >
            <Sk line w="50%" />
            <Sk className="mt-3" h={28} r={4} w={56} />
            <Sk className="mt-2" line w="70%" />
          </div>
        ))}
      </div>
      <Sk className="mb-6" h={36} r={8} w={420} />
      <Sk h={240} r={8} />
    </div>
  )
}

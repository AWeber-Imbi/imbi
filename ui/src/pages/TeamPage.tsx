import { Link, Navigate, useParams } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'

import { getProjectsSlim } from '@/api/endpoints'
import type { PullRequestCounts } from '@/api/pullRequestCounts'
import { useAgentUsage } from '@/components/agents/agentQueries'
import { agentsPath, ticketsPath } from '@/components/agents/agentsNav'
import { teamPath, Trend } from '@/components/teams/parts'
import {
  type TeamStats,
  useTeamMembers,
  useTeamStats,
} from '@/components/teams/teamData'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { ScoreBadge } from '@/components/ui/score-badge'
import { Sk } from '@/components/ui/skeleton'
import { PageTabs, ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { projectPath } from '@/lib/project-path'
import { queryKeys } from '@/lib/queryKeys'
import type { Agent } from '@/types'

const TABS = ['overview', 'projects', 'members', 'agents'] as const
type Tab = (typeof TABS)[number]

/**
 * Catalog › Teams › a team: its health and work, and its projects,
 * members and agents. The board is the tickets list of the team.
 */
// fallow-ignore-next-line complexity
export function TeamPage() {
  const { slug = '', tab = 'overview' } = useParams<{
    slug: string
    tab?: string
  }>()
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const canManage = useHasPermission('team:update', orgSlug)
  const { agents, error, isLoading, prCounts, stats, teams } =
    useTeamStats(orgSlug)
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
      id: 'projects',
      label: `Projects ${projects.length}`,
      path: teamPath(slug, 'projects'),
    },
    {
      id: 'members',
      label: `Members ${members.data?.length ?? s?.members ?? ''}`,
      path: teamPath(slug, 'members'),
    },
    {
      id: 'agents',
      label: `Agents ${teamAgents.length}`,
      path: teamPath(slug, 'agents'),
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
              Team board
            </Link>
          </Button>
          {canManage && (
            <Button asChild size="sm" variant="outline">
              <Link to={`/admin/teams/${encodeURIComponent(slug)}`}>
                Settings
              </Link>
            </Button>
          )}
        </>
      }
      entity={team?.name ?? slug}
      note={team?.description ?? undefined}
    >
      {isLoading || !team ? (
        <Sk h={96} r={8} />
      ) : (
        <>
          <Stats stats={s} />
          <PageTabs active={current} tabs={tabs} />
          {(current === 'overview' || current === 'projects') && (
            <ProjectsTable
              counts={prCounts}
              loading={projectsQuery.isLoading}
              projects={projects}
            />
          )}
          <div
            className={
              current === 'overview' ? 'mt-6 grid gap-6 md:grid-cols-2' : ''
            }
          >
            {(current === 'overview' || current === 'members') && (
              <MembersList error={members.error} members={members.data} />
            )}
            {(current === 'overview' || current === 'agents') && (
              <AgentsList agents={teamAgents} orgSlug={orgSlug} />
            )}
          </div>
        </>
      )}
    </ZonePage>
  )
}

function AgentsList({ agents, orgSlug }: { agents: Agent[]; orgSlug: string }) {
  const usage = useAgentUsage(orgSlug)
  const runs = new Map(
    (usage.data?.agents ?? []).map((a) => [a.agent_id, a.tasks]),
  )
  return (
    <Section count={agents.length} title="Agents">
      {agents.length === 0 ? (
        <Empty>No agents belong to this team.</Empty>
      ) : (
        agents.map((a) => (
          <Row key={a.slug}>
            <Link
              className="font-medium text-primary hover:underline"
              to={agentsPath('manage', a.slug)}
            >
              {a.name}
            </Link>
            <span className="ml-auto text-xs text-tertiary">
              {a.id && runs.has(a.id)
                ? `${runs.get(a.id)} runs in 30 days`
                : 'No runs in 30 days'}
            </span>
          </Row>
        ))
      )}
    </Section>
  )
}

function Empty({ children }: { children: React.ReactNode }) {
  return (
    <p className="px-4 py-6 text-center text-sm text-tertiary">{children}</p>
  )
}

function MembersList({
  error,
  members,
}: {
  error: Error | null
  members: undefined | { display_name: string; email: string }[]
}) {
  if (error) return <ErrorBanner error={error} title="Failed to load members" />
  return (
    <Section count={members?.length} title="Members">
      {members === undefined ? (
        <div className="p-4">
          <Sk h={40} r={6} />
        </div>
      ) : members.length === 0 ? (
        <Empty>This team has no members.</Empty>
      ) : (
        members.map((m) => (
          <Row key={m.email}>
            <Link
              className="text-primary hover:underline"
              to={`/users/${encodeURIComponent(m.email)}`}
            >
              {m.display_name}
            </Link>
            <span className="ml-auto text-xs text-tertiary">{m.email}</span>
          </Row>
        ))
      )}
    </Section>
  )
}

// fallow-ignore-next-line complexity
function ProjectsTable({
  counts,
  loading,
  projects,
}: {
  counts: PullRequestCounts | undefined
  loading: boolean
  projects: Awaited<ReturnType<typeof getProjectsSlim>>
}) {
  const terminals = counts?.environments ?? []
  const unshipped = new Map(
    (counts?.projects ?? []).map((c) => [c.project_id, c.unshipped]),
  )
  return (
    <Section count={projects.length} title="Projects">
      {loading ? (
        <div className="p-4">
          <Sk h={120} r={6} />
        </div>
      ) : projects.length === 0 ? (
        <Empty>This team owns no projects.</Empty>
      ) : (
        <table className="w-full text-sm">
          <thead>
            <tr className="text-xs text-tertiary">
              <th className="px-4 py-2 text-left font-medium">Project</th>
              <th className="px-4 py-2 text-left font-medium">Type</th>
              <th className="px-4 py-2 text-right font-medium">Score</th>
              <th className="px-4 py-2 text-left font-medium">Production</th>
              <th className="px-4 py-2 text-right font-medium">Unshipped</th>
            </tr>
          </thead>
          <tbody>
            {projects.map((p) => {
              const env = terminals.find((t) => p.current_releases?.[t])
              const release = env ? p.current_releases[env] : undefined
              return (
                <tr className="border-t border-tertiary" key={p.id}>
                  <td className="px-4 py-2">
                    <Link
                      className="font-medium text-primary hover:underline"
                      to={projectPath(p)}
                    >
                      {p.name}
                    </Link>
                  </td>
                  <td className="px-4 py-2 text-secondary">
                    {p.project_types.map((t) => t.name).join(', ')}
                  </td>
                  <td className="px-4 py-2 text-right">
                    <ScoreBadge score={p.score} />
                  </td>
                  <td className="px-4 py-2 font-mono text-xs text-secondary">
                    {release ? (release.tag ?? release.committish) : '—'}
                  </td>
                  <td className="px-4 py-2 text-right font-mono text-secondary tabular-nums">
                    {unshipped.get(p.id) ?? 0}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      )}
    </Section>
  )
}

function Row({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex items-center gap-3 border-t border-tertiary px-4 py-2 text-sm">
      {children}
    </div>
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
    <section className="overflow-hidden rounded-lg border border-tertiary bg-primary">
      <h2 className="px-4 py-3 text-sm font-medium text-primary">
        {title}
        {count !== undefined && (
          <span className="ml-2 font-normal text-tertiary">{count}</span>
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
    <div className="rounded-lg border border-tertiary bg-primary p-4">
      <div className="text-overline tracking-wide text-tertiary uppercase">
        {label}
      </div>
      <div className="mt-2 font-mono text-2xl text-primary tabular-nums">
        {value ?? '—'}
      </div>
      {sub && <div className="mt-1 text-xs text-tertiary">{sub}</div>}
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

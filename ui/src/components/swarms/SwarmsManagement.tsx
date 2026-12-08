import { useState } from 'react'

import { Link, useParams } from 'react-router-dom'

import { GitBranch, Plus } from 'lucide-react'

import { AdminSection } from '@/components/admin/AdminSection'
import { useAgentList } from '@/components/agents/agentQueries'
import { agentsPath } from '@/components/agents/agentsNav'
import { AdminTable } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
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
  const [running, setRunning] = useState<null | Swarm>(null)
  const q = search.trim().toLowerCase()
  const rows = (list.data ?? []).filter(
    (s) =>
      !q || `${s.name} ${s.description} ${s.slug}`.toLowerCase().includes(q),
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
          columns={[
            {
              header: 'Name',
              key: 'name',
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
              header: 'Origin',
              key: 'origin',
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
              header: 'Owner team',
              key: 'team',
              render: (s) => (
                <span className="text-sm">{s.owner_team?.name ?? '—'}</span>
              ),
            },
            {
              header: 'Agent',
              key: 'agent',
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
              header: 'State',
              key: 'state',
              render: (s) => <SwarmStateBadge swarm={s} />,
            },
          ]}
          emptyMessage={
            list.data?.length
              ? 'No swarms match the search.'
              : 'No swarms yet. A source or the editor adds them.'
          }
          getRowHref={(s) => agentsPath('swarms', s.slug)}
          getRowKey={(s) => s.slug}
          getRowLabel={(s) => s.name}
          loading={list.isLoading}
          rows={rows}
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

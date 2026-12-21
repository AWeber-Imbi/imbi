import { useState } from 'react'

import { Link, useSearchParams } from 'react-router-dom'

import { agentsPath } from '@/components/agents/agentsNav'
import { AdminTable } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { StatusBadge } from '@/components/ui/status-badge'
import { UserIdentity } from '@/components/ui/user-identity'
import { JsonBlock } from '@/components/workflows/JsonBlock'
import { ViewTab } from '@/components/workflows/WorkflowsManagement'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useUrlParam } from '@/hooks/useUrlParam'
import { lastSearch } from '@/lib/lastSearch'

import { Crumbs, PageState, RunProgress, StateBadge } from './parts'
import { isRunOpen, RUN_STATE, targetLabel } from './runs'
import { StartSwarmRunDialog } from './StartSwarmRunDialog'
import {
  useSwarm,
  useSwarmRuns,
  useSwarmVersion,
  useSwarmVersions,
} from './swarmQueries'
import type { Swarm } from './types'

/** One swarm: its runs, or its versions with a read-only definition. */
export function SwarmDetail({
  orgSlug,
  slug,
}: {
  orgSlug: string
  slug: string
}) {
  const [search] = useSearchParams()
  const tab = search.get('tab') === 'versions' ? 'versions' : 'runs'
  const swarm = useSwarm(orgSlug, slug)
  const runs = useSwarmRuns(orgSlug, slug)
  const canRun = useHasPermission('swarm:run', orgSlug)
  const canWrite = useHasPermission('swarm:write', orgSlug)
  const [starting, setStarting] = useState(false)

  if (!swarm.data) {
    return (
      <PageState
        back={agentsPath('swarms')}
        backLabel="Back to swarms"
        error={swarm.error}
        title="Failed to load the swarm"
      />
    )
  }
  const s = swarm.data
  const runnable = s.active_version !== null || s.draft_version !== null

  return (
    <div className="flex flex-col gap-5 p-8">
      <Crumbs
        current={s.name}
        links={[
          [agentsPath('swarms') + lastSearch(agentsPath('swarms')), 'Swarms'],
        ]}
      />
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="flex flex-col gap-2">
          <div className="flex items-center gap-3">
            <h1 className="text-h1">{s.name}</h1>
            <SwarmStateBadge swarm={s} />
          </div>
          {s.description && (
            <p className="text-secondary max-w-3xl text-sm">{s.description}</p>
          )}
          <div className="text-secondary flex gap-5 text-sm">
            <span>Origin: {s.origin === 'imbi' ? 'Imbi' : s.origin}</span>
            {s.owner_team && <span>Owner team: {s.owner_team.name}</span>}
          </div>
        </div>
        <div className="flex gap-2">
          <Button asChild variant="outline">
            <Link to={agentsPath('swarms', slug, 'edit')}>
              {canWrite && s.origin === 'imbi' ? 'Edit' : 'View definition'}
            </Link>
          </Button>
          {canRun && runnable && (
            <Button onClick={() => setStarting(true)}>Run</Button>
          )}
        </div>
      </div>

      <nav
        aria-label="Swarm views"
        className="border-tertiary flex gap-6 border-b"
      >
        <ViewTab active={tab === 'runs'} to={agentsPath('swarms', slug)}>
          Runs
        </ViewTab>
        <ViewTab
          active={tab === 'versions'}
          to={`${agentsPath('swarms', slug)}?tab=versions`}
        >
          Versions
        </ViewTab>
      </nav>

      {tab === 'versions' ? (
        <Versions orgSlug={orgSlug} slug={slug} />
      ) : runs.error ? (
        <ErrorBanner error={runs.error} title="Failed to load the runs" />
      ) : (
        <AdminTable
          columns={[
            {
              header: 'Started',
              key: 'started',
              render: (r) => (
                <RelativeTime className="text-sm" value={r.created_at} />
              ),
            },
            {
              header: 'Started by',
              interactive: true,
              key: 'by',
              render: (r) => <UserIdentity email={r.started_by} size="small" />,
            },
            {
              header: 'Target',
              key: 'target',
              render: (r) => (
                <span className="text-sm">{targetLabel(r.target)}</span>
              ),
            },
            {
              header: 'Progress',
              key: 'progress',
              render: (r) => <RunProgress counts={r.counts} />,
            },
            {
              header: 'State',
              key: 'state',
              render: (r) => (
                <span className="flex gap-1.5">
                  <StateBadge state={r.state} states={RUN_STATE} />
                  {r.options.dry_run === true && (
                    <Badge variant="outline">Dry run</Badge>
                  )}
                </span>
              ),
            },
          ]}
          emptyMessage="No runs yet."
          getRowHref={(r) => agentsPath('swarms', slug, 'runs', r.id)}
          getRowKey={(r) => r.id}
          getRowLabel={(r) => `Run ${r.id.slice(0, 8)}`}
          loading={runs.isLoading}
          rows={runs.data ?? []}
        />
      )}

      {starting && (
        <StartSwarmRunDialog
          onClose={() => setStarting(false)}
          orgSlug={orgSlug}
          runInProgress={!!runs.data?.some((r) => isRunOpen(r.state))}
          swarm={s}
        />
      )}
    </div>
  )
}

/** Active, draft, or a new version that waits for activation. */
export function SwarmStateBadge({ swarm }: { swarm: Swarm }) {
  const { active_version: active, draft_version: draft } = swarm
  if (active === null) return <StatusBadge status="info">Draft</StatusBadge>
  if (draft !== null && draft > active)
    return <StatusBadge status="warning">New version available</StatusBadge>
  return <StatusBadge status="success">Active v{active}</StatusBadge>
}

/** The versions, and the definition of the selected one (read-only). */
function Versions({ orgSlug, slug }: { orgSlug: string; slug: string }) {
  const versions = useSwarmVersions(orgSlug, slug)
  const [version, setVersion] = useUrlParam('version', '')
  const shown = Number(version) || null
  const detail = useSwarmVersion(orgSlug, slug, shown)
  return (
    <div className="flex flex-col gap-4">
      {versions.error ? (
        <ErrorBanner
          error={versions.error}
          title="Failed to load the versions"
        />
      ) : (
        <AdminTable
          actions={(v) => (
            <Button
              onClick={() => setVersion(String(v.version))}
              size="sm"
              variant={shown === v.version ? 'secondary' : 'ghost'}
            >
              View
            </Button>
          )}
          columns={[
            {
              header: 'Version',
              key: 'version',
              render: (v) => (
                <span className="font-mono text-sm">v{v.version}</span>
              ),
            },
            {
              header: 'State',
              key: 'state',
              render: (v) => (
                <StatusBadge
                  status={
                    v.state === 'active'
                      ? 'success'
                      : v.state === 'draft'
                        ? 'info'
                        : 'neutral'
                  }
                >
                  {v.state}
                </StatusBadge>
              ),
            },
            {
              header: 'Source commit',
              key: 'sha',
              render: (v) => (
                <span className="font-mono text-sm">
                  {v.source_commit_sha?.slice(0, 7) ?? '—'}
                </span>
              ),
            },
            {
              header: 'Updated',
              key: 'updated',
              render: (v) => (
                <RelativeTime className="text-sm" value={v.updated_at} />
              ),
            },
            {
              header: 'Activated by',
              key: 'activated',
              render: (v) =>
                v.activated_by ? (
                  <UserIdentity email={v.activated_by} size="small" />
                ) : (
                  <span className="text-sm">—</span>
                ),
            },
          ]}
          emptyMessage="No versions."
          getRowKey={(v) => String(v.version)}
          getRowLabel={(v) => `Version ${v.version}`}
          loading={versions.isLoading}
          rows={versions.data ?? []}
        />
      )}
      {detail.error && (
        <ErrorBanner
          error={detail.error}
          title={`Failed to load version ${shown}`}
        />
      )}
      {detail.data && (
        <div className="flex flex-col gap-3">
          <JsonBlock
            label={`workflow.toml of v${detail.data.version}, as JSON`}
            value={detail.data.definition}
          />
          {detail.data.files.map((f) => (
            <JsonBlock key={f.path} label={f.path} value={f.content} />
          ))}
        </div>
      )}
    </div>
  )
}

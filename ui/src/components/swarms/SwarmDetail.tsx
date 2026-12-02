import { useState } from 'react'

import { Link, useSearchParams } from 'react-router-dom'

import { agentsPath } from '@/components/agents/agentsNav'
import { AdminTable } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { Sk } from '@/components/ui/skeleton'
import { JsonBlock } from '@/components/workflows/JsonBlock'
import { useHasPermission } from '@/hooks/useHasPermission'
import { cn } from '@/lib/utils'

import { isRunOpen, targetLabel } from './runs'
import { StartSwarmRunDialog } from './StartSwarmRunDialog'
import {
  useSwarm,
  useSwarmRuns,
  useSwarmVersion,
  useSwarmVersions,
} from './swarmQueries'
import { RunProgress, RunStateBadge } from './SwarmRunDetail'
import type { Swarm } from './types'

/** One swarm: its runs, or its versions with a read-only definition. */
export function SwarmDetail({
  orgSlug,
  slug,
}: {
  orgSlug: string
  slug: string
}) {
  const [search, setSearch] = useSearchParams()
  const tab = search.get('tab') === 'versions' ? 'versions' : 'runs'
  const swarm = useSwarm(orgSlug, slug)
  const runs = useSwarmRuns(orgSlug, slug)
  const canRun = useHasPermission('swarm:run', orgSlug)
  const [starting, setStarting] = useState(false)

  if (swarm.error) {
    return (
      <div className="flex flex-col gap-4 p-8">
        <ErrorBanner error={swarm.error} title="Failed to load the swarm" />
        <Link className="text-action text-sm" to={agentsPath('swarms')}>
          Back to swarms
        </Link>
      </div>
    )
  }
  if (!swarm.data) {
    return (
      <div className="flex flex-col gap-4 p-8">
        <Sk h={32} r={6} w={240} />
        <Sk h={480} r={12} />
      </div>
    )
  }
  const s = swarm.data
  const runnable = s.active_version !== null || s.draft_version !== null

  return (
    <div className="flex flex-col gap-5 p-8">
      <nav
        aria-label="Breadcrumb"
        className="text-secondary flex gap-2 text-sm"
      >
        <Link className="hover:underline" to={agentsPath('swarms')}>
          Swarms
        </Link>
        <span aria-hidden="true">/</span>
        <span className="text-primary">{s.name}</span>
      </nav>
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
        {canRun && runnable && (
          <Button onClick={() => setStarting(true)}>Run</Button>
        )}
      </div>

      <nav
        aria-label="Swarm views"
        className="border-tertiary flex gap-6 border-b"
      >
        {(['runs', 'versions'] as const).map((t) => (
          <button
            aria-current={tab === t ? 'page' : undefined}
            className={cn(
              '-mb-px border-b-2 px-0.5 pb-2.5 text-sm',
              tab === t
                ? 'border-amber-border font-medium text-primary'
                : 'border-transparent text-secondary hover:text-primary',
            )}
            key={t}
            onClick={() => setSearch(t === 'runs' ? {} : { tab: t })}
            type="button"
          >
            {t === 'runs' ? 'Runs' : 'Versions'}
          </button>
        ))}
      </nav>

      {tab === 'runs' ? (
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
              key: 'by',
              render: (r) => <span className="text-sm">{r.started_by}</span>,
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
                  <RunStateBadge state={r.state} />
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
      ) : (
        <Versions orgSlug={orgSlug} slug={slug} />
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
  if (active === null) return <Badge variant="info">Draft</Badge>
  if (draft !== null && draft > active)
    return <Badge variant="warning">New version available</Badge>
  return <Badge variant="success">Active v{active}</Badge>
}

/** The versions, and the definition of the selected one (read-only). */
function Versions({ orgSlug, slug }: { orgSlug: string; slug: string }) {
  const versions = useSwarmVersions(orgSlug, slug)
  const [shown, setShown] = useState<null | number>(null)
  const detail = useSwarmVersion(orgSlug, slug, shown)
  return (
    <div className="flex flex-col gap-4">
      <AdminTable
        actions={(v) => (
          <Button
            onClick={() => setShown(v.version)}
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
              <Badge
                variant={
                  v.state === 'active'
                    ? 'success'
                    : v.state === 'draft'
                      ? 'info'
                      : 'neutral'
                }
              >
                {v.state}
              </Badge>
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
            render: (v) => (
              <span className="text-sm">{v.activated_by ?? '—'}</span>
            ),
          },
        ]}
        emptyMessage="No versions."
        getRowKey={(v) => String(v.version)}
        getRowLabel={(v) => `Version ${v.version}`}
        loading={versions.isLoading}
        rows={versions.data ?? []}
      />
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

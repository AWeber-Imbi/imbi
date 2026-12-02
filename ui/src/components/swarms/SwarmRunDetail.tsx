import { useState } from 'react'

import { Link } from 'react-router-dom'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { controlSwarmRun, getProjectsSlim } from '@/api/endpoints'
import { agentsPath } from '@/components/agents/agentsNav'
import { formatCost } from '@/components/agents/taskEvents'
import { AdminTable } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Input } from '@/components/ui/input'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { Sk } from '@/components/ui/skeleton'
import { formatDuration } from '@/components/workflows/runs'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'
import { queryKeys } from '@/lib/queryKeys'
import { cn } from '@/lib/utils'

import {
  countOf,
  isRunOpen,
  lastAttempts,
  PROJECT_STATE,
  type ProjectRunResult,
  reasonText,
  resultText,
  retryable,
  RUN_STATE,
  targetLabel,
  TILES,
} from './runs'
import { useSwarm, useSwarmRun } from './swarmQueries'
import type { ProjectRun, Selection, SwarmRunState } from './types'

/** The controls that ask first. */
type Confirmed = 'cancel' | 'retry-failed'
type Control = 'cancel' | 'pause' | 'resume' | 'retry-failed'

/** The colour of each part of the progress bar, by project run state. */
const BAR: Record<string, string> = {
  active: 'bg-(--text-color-info)',
  cancelled: 'bg-(--border-color-secondary)',
  conflict: 'bg-(--text-color-warning)',
  failed: 'bg-(--text-color-danger)',
  interrupted: 'bg-(--text-color-warning)',
  pending: 'bg-(--border-color-tertiary)',
  skipped: 'bg-(--text-color-tertiary)',
  succeeded: 'bg-(--text-color-success)',
}

export function ProjectRunBadge({ state }: { state: string }) {
  const s = PROJECT_STATE[state] ?? {
    label: state,
    variant: 'neutral' as const,
  }
  return <Badge variant={s.variant}>{s.label}</Badge>
}

/** A bar with one part for each project run state. */
export function RunProgress({ counts }: { counts: Record<string, number> }) {
  const total = Object.values(counts).reduce((a, b) => a + b, 0)
  if (!total) return <span className="text-tertiary text-sm">—</span>
  return (
    <div className="flex w-40 flex-col gap-1">
      <div className="bg-secondary flex h-1.5 overflow-hidden rounded-full">
        {Object.keys(BAR).map((state) =>
          counts[state] ? (
            <span
              className={BAR[state]}
              key={state}
              style={{ width: `${(counts[state] / total) * 100}%` }}
              title={`${PROJECT_STATE[state].label}: ${counts[state]}`}
            />
          ) : null,
        )}
      </div>
      <span className="text-tertiary font-mono text-[11px]">
        {countOf(counts, [
          'succeeded',
          'skipped',
          'failed',
          'cancelled',
          'conflict',
          'interrupted',
        ])}{' '}
        of {total} done
      </span>
    </div>
  )
}

export function RunStateBadge({ state }: { state: SwarmRunState }) {
  const s = RUN_STATE[state]
  return <Badge variant={s.variant}>{s.label}</Badge>
}

/** One run of a swarm (design 4). */
export function SwarmRunDetail({
  orgSlug,
  runId,
  slug,
}: {
  orgSlug: string
  runId: string
  slug: string
}) {
  const swarm = useSwarm(orgSlug, slug)
  const { projectRuns, run, selections } = useSwarmRun(orgSlug, slug, runId)
  const canRun = useHasPermission('swarm:run', orgSlug)
  const queryClient = useQueryClient()
  const [asking, setAsking] = useState<Confirmed | null>(null)
  const [tile, setTile] = useState<null | string>(null)
  const [search, setSearch] = useState('')
  const control = useMutation({
    mutationFn: (action: Control) =>
      controlSwarmRun(orgSlug, slug, runId, action),
    onError: (error) => toast.error(extractApiErrorDetail(error)),
    onSuccess: () =>
      queryClient.invalidateQueries({
        queryKey: queryKeys.swarms(orgSlug, slug, 'runs'),
      }),
  })

  const error = run.error ?? swarm.error
  if (error) {
    return (
      <div className="flex flex-col gap-4 p-8">
        <ErrorBanner error={error} title="Failed to load the run" />
        <Link className="text-action text-sm" to={agentsPath('swarms', slug)}>
          Back to the swarm
        </Link>
      </div>
    )
  }
  if (!run.data || !swarm.data) {
    return (
      <div className="flex flex-col gap-4 p-8">
        <Sk h={32} r={6} w={320} />
        <Sk h={480} r={12} />
      </div>
    )
  }
  const r = run.data
  const dryRun = r.options.dry_run === true
  const rows = lastAttempts(projectRuns.data ?? [])
  const states = TILES.find((t) => t.label === tile)?.states
  const q = search.trim().toLowerCase()
  const shown = rows.filter(
    (p) =>
      (!states || states.includes(p.state)) &&
      (!q || p.project_slug.toLowerCase().includes(q)),
  )
  const failed = retryable(r.counts)
  const inProgress = countOf(r.counts, ['active'])
  const reason = reasonText(r.reason)
  const elapsed =
    (r.ended_at ? Date.parse(r.ended_at) : Date.now()) -
    Date.parse(r.created_at)
  const results = rows.map((p) => p.result as null | ProjectRunResult)
  const ask: Record<
    Confirmed,
    { confirm: string; text: string; title: string }
  > = {
    cancel: {
      confirm: 'Cancel run',
      text: `${inProgress} project ${inProgress === 1 ? 'run is' : 'runs are'} in progress. Each one can still finish its current action.`,
      title: 'Cancel the run?',
    },
    'retry-failed': {
      confirm: 'Retry',
      text: `Starts a new attempt for ${failed} failed ${failed === 1 ? 'project' : 'projects'}. Each one starts again from a clean clone.`,
      title: 'Retry the failed projects?',
    },
  }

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
        <Link className="hover:underline" to={agentsPath('swarms', slug)}>
          {swarm.data.name}
        </Link>
        <span aria-hidden="true">/</span>
        <span className="text-primary font-mono">{r.id.slice(0, 8)}</span>
      </nav>

      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="flex flex-col gap-2">
          <div className="flex flex-wrap items-center gap-3">
            <h1 className="text-h1">{swarm.data.name}</h1>
            <Badge variant="neutral">v{r.version}</Badge>
            <RunStateBadge state={r.state} />
            {dryRun && <Badge variant="outline">Dry run</Badge>}
          </div>
          {reason && <p className="text-warning text-sm">{reason}</p>}
          <div className="text-secondary flex flex-wrap gap-x-5 gap-y-1 text-sm">
            <span>Started by {r.started_by}</span>
            <RelativeTime value={r.created_at} />
            <span>Target: {targetLabel(r.target)}</span>
            <span>Concurrency {String(r.options.concurrency ?? 1)}</span>
            {r.options.exit_on_error === true && (
              <span>Stops at the first failure</span>
            )}
          </div>
        </div>
        {canRun && (
          <div className="flex gap-2">
            {(r.state === 'selecting' || r.state === 'running') && (
              <Button
                disabled={control.isPending}
                onClick={() => control.mutate('pause')}
                variant="outline"
              >
                Pause
              </Button>
            )}
            {r.state === 'paused' && (
              <Button
                disabled={control.isPending}
                onClick={() => control.mutate('resume')}
                variant="outline"
              >
                Resume
              </Button>
            )}
            {failed > 0 &&
              (r.state === 'running' || r.state === 'finished') && (
                <Button
                  disabled={control.isPending}
                  onClick={() => setAsking('retry-failed')}
                  variant="outline"
                >
                  Retry failed
                </Button>
              )}
            {isRunOpen(r.state) && (
              <Button
                disabled={control.isPending}
                onClick={() => setAsking('cancel')}
                variant="outline"
              >
                Cancel
              </Button>
            )}
          </div>
        )}
      </div>

      <SelectionSummary
        orgSlug={orgSlug}
        rows={selections.data ?? []}
        selecting={r.state === 'selecting' && !r.selection_done_at}
      />

      <div className="grid grid-cols-7 gap-2 max-lg:grid-cols-4">
        {TILES.map((t) => (
          <button
            aria-pressed={tile === t.label}
            className={cn(
              'flex flex-col gap-1 rounded-lg border border-tertiary bg-primary p-3 text-left',
              tile === t.label && 'border-amber-border',
            )}
            key={t.label}
            onClick={() => setTile(tile === t.label ? null : t.label)}
            type="button"
          >
            <span className="text-tertiary text-xs">{t.label}</span>
            <span className="font-mono text-xl tabular-nums">
              {countOf(r.counts, t.states)}
            </span>
            {t.label === 'Succeeded' && (
              <span className="text-tertiary text-[11px]">
                {results.filter((x) => x?.pull_request_url).length} pull
                request, {results.filter((x) => x?.pushed_commit).length}{' '}
                pushed, {results.filter((x) => x?.no_change).length} no change
              </span>
            )}
          </button>
        ))}
      </div>

      <div className="text-secondary flex gap-5 text-sm">
        <span>
          Cost <span className="font-mono">{formatCost(Number(r.cost))}</span>
          {r.cost_limit !== null && (
            <>
              {' '}
              of{' '}
              <span className="font-mono">
                {formatCost(Number(r.cost_limit))}
              </span>
            </>
          )}
        </span>
        <span>Elapsed {formatDuration(elapsed)}</span>
      </div>

      <Input
        aria-label="Search projects"
        className="max-w-xs"
        onChange={(e) => setSearch(e.target.value)}
        placeholder="Search projects"
        value={search}
      />
      <AdminTable
        columns={[
          {
            header: 'Project',
            key: 'project',
            render: (p) => (
              <span className="font-mono text-sm">{p.project_slug}</span>
            ),
          },
          {
            header: 'State',
            key: 'state',
            render: (p) => <ProjectRunBadge state={p.state} />,
          },
          {
            header: 'Result',
            interactive: (p) =>
              !!(p.result as null | ProjectRunResult)?.pull_request_url,
            key: 'result',
            render: (p) => <ResultCell dryRun={dryRun} row={p} />,
          },
          {
            cellAlign: 'right',
            header: 'Attempt',
            headerAlign: 'right',
            key: 'attempt',
            render: (p) => (
              <span className="font-mono text-sm">{p.attempt}</span>
            ),
          },
          {
            cellAlign: 'right',
            header: 'Duration',
            headerAlign: 'right',
            key: 'duration',
            render: (p) => (
              <span className="font-mono text-sm">
                {p.ended_at
                  ? formatDuration(
                      Date.parse(p.ended_at) - Date.parse(p.created_at),
                    )
                  : '—'}
              </span>
            ),
          },
          {
            cellAlign: 'right',
            header: 'Cost',
            headerAlign: 'right',
            key: 'cost',
            render: (p) => (
              <span className="font-mono text-sm">
                {p.cost_total === null ? '—' : formatCost(Number(p.cost_total))}
              </span>
            ),
          },
        ]}
        emptyMessage={
          rows.length ? 'No project runs match.' : 'No project runs yet.'
        }
        getRowHref={(p) => agentsPath('swarms', slug, 'runs', runId, p.id)}
        getRowKey={(p) => p.id}
        getRowLabel={(p) => p.project_slug}
        loading={projectRuns.isLoading}
        rows={shown}
      />

      {asking && (
        <ConfirmDialog
          confirmLabel={ask[asking].confirm}
          description={ask[asking].text}
          onCancel={() => setAsking(null)}
          onConfirm={() => {
            control.mutate(asking)
            setAsking(null)
          }}
          open
          title={ask[asking].title}
        />
      )}
    </div>
  )
}

function ResultCell({ dryRun, row }: { dryRun: boolean; row: ProjectRun }) {
  const result = row.result as null | ProjectRunResult
  const text = resultText(result, dryRun) ?? row.outcome_reason
  if (result?.pull_request_url) {
    return (
      <a
        className="text-action text-sm hover:underline"
        href={result.pull_request_url}
        rel="noreferrer"
        target="_blank"
      >
        {text}
      </a>
    )
  }
  return <span className="text-secondary text-sm">{text ?? '—'}</span>
}

/** The planner result: selected and not selected, with the reasons. */
function SelectionSummary({
  orgSlug,
  rows,
  selecting,
}: {
  orgSlug: string
  rows: Selection[]
  selecting: boolean
}) {
  const projects = useQuery({
    enabled: rows.some((s) => !s.selected),
    queryFn: ({ signal }) => getProjectsSlim(orgSlug, signal),
    queryKey: queryKeys.projectsSlim(orgSlug),
    select: (list) => new Map(list.map((p) => [p.id, p.slug])),
  })
  const slugOf = (id: string) => projects.data?.get(id) ?? id
  const notSelected = rows.filter((s) => !s.selected)
  const selected = rows.length - notSelected.length
  if (selecting) {
    return (
      <p className="text-secondary text-sm">
        Selecting projects. Checked {rows.length} so far.
      </p>
    )
  }
  if (!rows.length) return null
  return (
    <details className="border-tertiary rounded-lg border p-3 text-sm">
      <summary className="cursor-pointer">
        {selected} selected, {notSelected.length} not selected
      </summary>
      <p className="text-tertiary mt-2 text-xs">
        The selection is a first check. A project run checks its conditions
        again and can still end as Skipped.
      </p>
      <ul className="mt-2 flex flex-col gap-1">
        {notSelected.map((s) => (
          <li className="flex gap-3" key={s.project_id}>
            <span className="font-mono">{slugOf(s.project_id)}</span>
            <span className="text-secondary">
              {(s.reason ?? 'unknown').replace(/_/g, ' ')}
              {s.detail && `: ${s.detail}`}
            </span>
          </li>
        ))}
      </ul>
    </details>
  )
}

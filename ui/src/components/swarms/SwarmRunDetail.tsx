import { useState } from 'react'

import { Link } from 'react-router-dom'

import { useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { controlSwarmRun } from '@/api/endpoints'
import { agentsPath, ticketsPath } from '@/components/agents/agentsNav'
import { formatCost } from '@/components/agents/taskEvents'
import { AdminTable } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Input } from '@/components/ui/input'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { UserIdentity } from '@/components/ui/user-identity'
import { durationMs, formatDuration } from '@/components/workflows/runs'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useProjectsSlimMap } from '@/hooks/useProjectsSlimMap'
import { useUrlParam, useUrlSearch } from '@/hooks/useUrlParam'
import { extractApiErrorDetail } from '@/lib/apiError'
import { lastSearch } from '@/lib/lastSearch'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import { cn } from '@/lib/utils'

import { Crumbs, PageState, PullRequestLink, StateBadge } from './parts'
import {
  countOf,
  isRunLive,
  lastAttempts,
  noticeText,
  PROJECT_STATE,
  type ProjectRunResult,
  reasonText,
  resultText,
  RUN_STATE,
  targetLabel,
  TILES,
} from './runs'
import {
  useProjectRuns,
  useRunSelections,
  useSwarm,
  useSwarmRun,
} from './swarmQueries'
import type { ProjectRun, Selection } from './types'

/** The controls that ask first. */
type Confirmed = 'cancel' | 'retry-failed'
type Control = 'cancel' | 'pause' | 'resume' | 'retry-failed'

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
  const run = useSwarmRun(orgSlug, slug, runId)
  const projectRuns = useProjectRuns(orgSlug, slug, run.data)
  const selections = useRunSelections(orgSlug, slug, run.data)
  const canRun = useHasPermission('swarm:run', orgSlug)
  const queryClient = useQueryClient()
  const [asking, setAsking] = useState<Confirmed | null>(null)
  const [tile, setTile] = useUrlParam('show', '')
  const [search, setSearch] = useUrlSearch()
  const control = useMutation({
    mutationFn: (action: Control) =>
      controlSwarmRun(orgSlug, slug, runId, action),
    onError: (error) => toast.error(extractApiErrorDetail(error)),
    onSuccess: () =>
      queryClient.invalidateQueries({
        queryKey: queryKeys.swarms(orgSlug, slug, 'runs'),
      }),
  })

  if (!run.data || !swarm.data) {
    return (
      <PageState
        back={agentsPath('swarms', slug)}
        backLabel="Back to the swarm"
        error={run.error ?? swarm.error}
        title="Failed to load the run"
      />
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
  const failed = countOf(r.counts, ['failed', 'interrupted'])
  const inProgress = countOf(r.counts, ['active'])
  const reason = reasonText(r.reason)
  const plannerDetail = reason && (r.planner_notice || r.planner_outcome_reason)
  const elapsed = durationMs(
    r.created_at,
    r.ended_at ?? new Date().toISOString(),
  )
  const split = { no_change: 0, pull_request_url: 0, pushed_commit: 0 }
  for (const p of rows) {
    const result = p.result as null | ProjectRunResult
    for (const key of Object.keys(split) as (keyof typeof split)[])
      if (result?.[key]) split[key] += 1
  }
  const controls: { label: string; on: () => void; show: boolean }[] = [
    {
      label: 'Pause',
      on: () => control.mutate('pause'),
      show: r.state === 'selecting' || r.state === 'running',
    },
    {
      label: 'Resume',
      on: () => control.mutate('resume'),
      show: r.state === 'paused',
    },
    {
      label: 'Retry failed',
      on: () => setAsking('retry-failed'),
      show: failed > 0 && (r.state === 'running' || r.state === 'finished'),
    },
    {
      label: 'Cancel',
      on: () => setAsking('cancel'),
      show: isRunLive(r),
    },
  ]
  const ask: Record<
    Confirmed,
    { confirm: string; text: string; title: string }
  > = {
    cancel: {
      confirm: 'Cancel run',
      text: `${plural(inProgress, { one: '# project run is', other: '# project runs are' })} in progress. Each one can still finish its current action.`,
      title: 'Cancel the run?',
    },
    'retry-failed': {
      confirm: 'Retry',
      text: `Starts a new attempt for ${plural(failed, { one: '# failed project', other: '# failed projects' })}. Each one starts again from a clean clone.`,
      title: 'Retry the failed projects?',
    },
  }

  return (
    <div className="flex flex-col gap-5 p-8">
      <Crumbs
        current={<span className="font-mono">{r.id.slice(0, 8)}</span>}
        links={[
          [agentsPath('swarms') + lastSearch(agentsPath('swarms')), 'Swarms'],
          [agentsPath('swarms', slug), swarm.data.name],
        ]}
      />

      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="flex flex-col gap-2">
          <div className="flex flex-wrap items-center gap-3">
            <h1 className="text-h1">{swarm.data.name}</h1>
            <Badge variant="neutral">v{r.version}</Badge>
            <StateBadge state={r.state} states={RUN_STATE} />
            {dryRun && <Badge variant="outline">Dry run</Badge>}
          </div>
          {reason && <p className="text-warning text-sm">{reason}</p>}
          {plannerDetail && (
            <p className="text-secondary font-mono text-sm wrap-break-word">
              {plannerDetail}
            </p>
          )}
          <div className="text-secondary flex flex-wrap gap-x-5 gap-y-1 text-sm">
            <span className="flex items-center gap-1.5">
              Started by <UserIdentity email={r.started_by} size="small" />
            </span>
            <RelativeTime focusable value={r.created_at} />
            <span>Target: {targetLabel(r.target)}</span>
            {r.planner_ticket_short_id && (
              <Link
                className="text-action hover:underline"
                to={ticketsPath(orgSlug, r.planner_ticket_short_id)}
              >
                Planner ticket {r.planner_ticket_short_id}
              </Link>
            )}
            <span>Concurrency {String(r.options.concurrency ?? 1)}</span>
            {r.options.exit_on_error === true && (
              <span>Stops at the first failure</span>
            )}
          </div>
        </div>
        {canRun && (
          <div className="flex gap-2">
            {controls
              .filter((c) => c.show)
              .map((c) => (
                <Button
                  disabled={control.isPending}
                  key={c.label}
                  onClick={c.on}
                  variant="outline"
                >
                  {c.label}
                </Button>
              ))}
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
            onClick={() => setTile(tile === t.label ? '' : t.label)}
            type="button"
          >
            <span className="text-tertiary text-xs">{t.label}</span>
            <span className="font-mono text-xl tabular-nums">
              {countOf(r.counts, t.states)}
            </span>
            {t.label === 'Succeeded' && (
              <span className="text-tertiary text-[11px]">
                {split.pull_request_url} pull request, {split.pushed_commit}{' '}
                pushed, {split.no_change} no change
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
      {projectRuns.error && (
        <ErrorBanner
          error={projectRuns.error}
          title="Failed to load the project runs"
        />
      )}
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
            interactive: (p) => !!p.short_id,
            key: 'state',
            render: (p) => <StateCell orgSlug={orgSlug} row={p} />,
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
            key: 'attempt',
            render: (p) => (
              <span className="font-mono text-sm">{p.attempt}</span>
            ),
          },
          {
            cellAlign: 'right',
            header: 'Duration',
            key: 'duration',
            render: (p) => (
              <span className="font-mono text-sm">
                {formatDuration(durationMs(p.created_at, p.ended_at))}
              </span>
            ),
          },
          {
            cellAlign: 'right',
            header: 'Cost',
            key: 'cost',
            render: (p) => (
              <span className="font-mono text-sm">
                {p.cost_total === null ? '—' : formatCost(Number(p.cost_total))}
              </span>
            ),
          },
        ]}
        emptyMessage={
          rows.length
            ? 'No project runs match.'
            : projectRuns.error
              ? 'The project runs did not load.'
              : 'No project runs yet.'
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
  if (result?.pull_request_url)
    return (
      <PullRequestLink url={result.pull_request_url}>{text}</PullRequestLink>
    )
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
  const { projectsById } = useProjectsSlimMap(orgSlug)
  const slugOf = (id: string) => projectsById.get(id)?.slug ?? id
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

/** The state, the ticket link, and the last notice of the ticket. */
function StateCell({ orgSlug, row }: { orgSlug: string; row: ProjectRun }) {
  const notice = noticeText(row)
  return (
    <div className="flex flex-col gap-1">
      <div className="flex items-center gap-2">
        <StateBadge state={row.state} states={PROJECT_STATE} />
        {row.short_id && (
          <Link
            className="text-action font-mono text-xs hover:underline"
            to={ticketsPath(orgSlug, row.short_id)}
          >
            {row.short_id}
          </Link>
        )}
      </div>
      {notice && (
        <span
          className="text-secondary max-w-md truncate text-xs"
          title={notice}
        >
          {notice}
        </span>
      )}
    </div>
  )
}

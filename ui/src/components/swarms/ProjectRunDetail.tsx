import type { ReactNode } from 'react'

import { Link } from 'react-router-dom'

import { agentsPath, ticketsPath } from '@/components/agents/agentsNav'
import { formatCost } from '@/components/agents/taskEvents'
import { Badge } from '@/components/ui/badge'
import { JsonBlock } from '@/components/workflows/JsonBlock'
import { durationMs, formatDuration } from '@/components/workflows/runs'

import { Crumbs, PageState, PullRequestLink, StateBadge } from './parts'
import { PROJECT_STATE, type ProjectRunResult, resultText } from './runs'
import { useProjectRuns, useSwarm, useSwarmRun } from './swarmQueries'

/**
 * One project run (design 5). The events and the conversation are on
 * its ticket; this page shows the result and the other attempts.
 */
export function ProjectRunDetail({
  orgSlug,
  projectRunId,
  runId,
  slug,
}: {
  orgSlug: string
  projectRunId: string
  runId: string
  slug: string
}) {
  const swarm = useSwarm(orgSlug, slug)
  const run = useSwarmRun(orgSlug, slug, runId)
  const projectRuns = useProjectRuns(orgSlug, slug, run.data)
  const runPath = agentsPath('swarms', slug, 'runs', runId)
  const row = projectRuns.data?.find((p) => p.id === projectRunId)

  if (!row || !run.data || !swarm.data) {
    const error = run.error ?? projectRuns.error ?? swarm.error
    return (
      <PageState
        back={runPath}
        backLabel="Back to the run"
        error={
          error ?? (projectRuns.data ? new Error('No such project run') : null)
        }
        title="Failed to load the project run"
      />
    )
  }
  const result = row.result as null | ProjectRunResult
  const dryRun = run.data.options.dry_run === true
  const attempts = (projectRuns.data ?? []).filter(
    (p) => p.project_id === row.project_id,
  )

  return (
    <div className="flex flex-col gap-5 p-8">
      <Crumbs
        current={<span className="font-mono">{row.project_slug}</span>}
        links={[
          [agentsPath('swarms', slug), swarm.data.name],
          [
            runPath,
            <span className="font-mono" key="run">
              {runId.slice(0, 8)}
            </span>,
          ],
        ]}
      />

      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-h1 font-mono">{row.project_slug}</h1>
          <StateBadge state={row.state} states={PROJECT_STATE} />
          <Badge variant="neutral">
            {swarm.data.name} v{run.data.version}
          </Badge>
          {dryRun && <Badge variant="outline">Dry run</Badge>}
        </div>
        <div className="text-secondary flex flex-wrap gap-x-5 gap-y-1 text-sm">
          <span>Attempt {row.attempt}</span>
          {row.ended_at && (
            <span>
              {formatDuration(durationMs(row.created_at, row.ended_at))}
            </span>
          )}
          {row.cost_total !== null && (
            <span className="font-mono">
              {formatCost(Number(row.cost_total))}
            </span>
          )}
          {row.short_id && (
            <Link
              className="text-action hover:underline"
              to={ticketsPath(orgSlug, row.short_id)}
            >
              Ticket {row.short_id}: events and conversation
            </Link>
          )}
        </div>
      </div>

      <Field label="Result">
        {result?.pull_request_url ? (
          <PullRequestLink url={result.pull_request_url} />
        ) : (
          (resultText(result, dryRun) ?? row.outcome_reason ?? '—')
        )}
      </Field>
      {result?.detail && <Field label="Detail">{result.detail}</Field>}
      {result?.diff_stat && (
        <Field label="Diff stat">
          <span className="font-mono">{result.diff_stat}</span>
        </Field>
      )}
      {result?.patch && <JsonBlock label="Patch" value={result.patch} />}
      {row.state === 'conflict' && (
        <JsonBlock
          label="Branch heads (the commit that Imbi recorded last)"
          value={row.branch_heads}
        />
      )}
      {row.external_writes.length > 0 && (
        <JsonBlock
          label={
            row.state === 'interrupted'
              ? 'Writes that the attempt reported. A retry can do them again.'
              : 'External writes'
          }
          value={row.external_writes}
        />
      )}

      {attempts.length > 1 && (
        <Field label="Attempts">
          <ul className="flex flex-col gap-1">
            {attempts.map((a) => (
              <li className="flex items-center gap-3" key={a.id}>
                <Link
                  className="text-action font-mono hover:underline"
                  to={`${runPath}/${a.id}`}
                >
                  Attempt {a.attempt}
                </Link>
                <StateBadge state={a.state} states={PROJECT_STATE} />
              </li>
            ))}
          </ul>
        </Field>
      )}
    </div>
  )
}

function Field({ children, label }: { children: ReactNode; label: string }) {
  return (
    <div className="flex flex-col gap-1">
      <span className="text-tertiary text-xs">{label}</span>
      <div className="text-sm">{children}</div>
    </div>
  )
}

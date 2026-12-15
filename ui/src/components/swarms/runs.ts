import type { BadgeProps } from '@/components/ui/badge'
import { plural } from '@/lib/plural'

import type { ProjectRun, SwarmRun, SwarmRunState } from './types'

export type Variant = NonNullable<BadgeProps['variant']>

export const RUN_STATE: Record<
  SwarmRunState,
  { label: string; variant: Variant }
> = {
  cancelled: { label: 'Cancelled', variant: 'neutral' },
  failed: { label: 'Failed', variant: 'danger' },
  finished: { label: 'Done', variant: 'success' },
  paused: { label: 'Paused', variant: 'warning' },
  running: { label: 'Running', variant: 'info' },
  selecting: { label: 'Selecting', variant: 'info' },
}

/** The project run states (``swarms.project_runs.state``). */
export const PROJECT_STATE: Record<
  string,
  { label: string; variant: Variant }
> = {
  active: { label: 'Running', variant: 'info' },
  cancelled: { label: 'Cancelled', variant: 'neutral' },
  conflict: { label: 'Conflict', variant: 'warning' },
  failed: { label: 'Failed', variant: 'danger' },
  interrupted: { label: 'Interrupted', variant: 'warning' },
  pending: { label: 'Queued', variant: 'neutral' },
  skipped: { label: 'Skipped', variant: 'neutral' },
  succeeded: { label: 'Succeeded', variant: 'success' },
}

/** The count tiles of a run. Each tile filters the project run table. */
export const TILES: { label: string; states: string[] }[] = [
  { label: 'Queued', states: ['pending'] },
  { label: 'Running', states: ['active'] },
  { label: 'Succeeded', states: ['succeeded'] },
  { label: 'Skipped', states: ['skipped'] },
  { label: 'Failed', states: ['failed'] },
  { label: 'Cancelled', states: ['cancelled'] },
  { label: 'Needs attention', states: ['conflict', 'interrupted'] },
]

/** Why a run paused or ended, as a sentence. Unknown codes show as is. */
const REASONS: Record<string, string> = {
  cost_limit: 'Paused by the cost limit',
  model_not_configured: 'Paused: the model of the owner team is not set',
  paused_by_person: 'Paused by a person',
  planner_not_made: 'The planner task was not made',
  spend_cap: 'Paused by the spend cap of the agent',
  too_many_projects:
    'The selection is larger than the organization maximum. No project run started.',
}

/** The result fields that a project run ticket returns (PROJECT_RUN_OUTPUT). */
export interface ProjectRunResult {
  detail?: null | string
  diff_stat?: null | string
  no_change?: boolean
  patch?: null | string
  pull_request_number?: null | number
  pull_request_url?: null | string
  pushed_commit?: null | string
  result?: string
}

/**
 * The attempts that a person can add after a project run: "Resume" (a
 * failed attempt with a kept workspace) and "Re-run followup" (an ended
 * attempt that opened a pull request). Only for the last attempt of a
 * project, in a run that is not paused or ended by a cancel or a
 * failure. The API checks the same rules.
 */
export function attemptActions(
  row: ProjectRun,
  {
    hasFollowup,
    isLast,
    runState,
  }: { hasFollowup: boolean; isLast: boolean; runState: SwarmRunState },
  now = Date.now(),
): { rerunFollowup: boolean; resume: boolean } {
  if (!isLast || ['cancelled', 'failed', 'paused'].includes(runState))
    return { rerunFollowup: false, resume: false }
  const result = row.result as null | ProjectRunResult
  return {
    rerunFollowup:
      hasFollowup &&
      result?.pull_request_number != null &&
      row.state !== 'active' &&
      row.state !== 'pending',
    resume:
      row.state === 'failed' &&
      !!row.workspace &&
      Date.parse(row.workspace.expires_at) > now,
  }
}

/**
 * What a definition can do, for the start dialog (design 3): the same
 * list as the activation confirmation. `pushesDefaultBranch` comes from
 * the API, which owns that rule (D6).
 */
export function capabilities(
  definition: Record<string, unknown>,
  pushesDefaultBranch: boolean,
): string[] {
  const actions = Array.isArray(definition.actions)
    ? (definition.actions as { type?: string }[])
    : []
  const count = (type: string) =>
    actions.filter((a) => (a.type ?? 'callable') === type).length
  const git = (definition.git ?? {}) as { clone?: boolean }
  const lines: string[] = []
  if (count('shell')) lines.push('Runs shell commands')
  if (count('callable')) lines.push('Runs Python callables')
  const prompts = count('claude')
  if (prompts)
    lines.push(
      `Runs ${plural(prompts, { one: '# Claude prompt', other: '# Claude prompts' })}`,
    )
  if (pushesDefaultBranch)
    lines.push('Pushes to the default branch with no review')
  else if (git.clone !== false) lines.push('Opens pull requests')
  if (count('imbi')) lines.push('Writes to the Imbi API')
  if (count('github')) lines.push('Changes repository settings')
  return lines
}

/** The sum of the counts of `states`. */
export function countOf(
  counts: Record<string, number>,
  states: string[],
): number {
  return states.reduce((n, s) => n + (counts[s] ?? 0), 0)
}

/** Whether a definition has an action in the followup stage. */
export function hasFollowup(definition: Record<string, unknown>): boolean {
  return (
    Array.isArray(definition.actions) &&
    (definition.actions as { stage?: string }[]).some(
      (a) => a.stage === 'followup',
    )
  )
}

/** An open run, or a failed run with project runs that run or wait:
 * Cancel can still end them, so the page keeps the counts current. */
export function isRunLive(run: SwarmRun): boolean {
  return (
    isRunOpen(run.state) ||
    (run.state === 'failed' && countOf(run.counts, ['active', 'pending']) > 0)
  )
}

export function isRunOpen(state: SwarmRunState): boolean {
  return state === 'selecting' || state === 'running' || state === 'paused'
}

/** The last attempt of each project. */
export function lastAttempts(rows: ProjectRun[]): ProjectRun[] {
  const last = new Map<string, ProjectRun>()
  for (const row of rows) {
    const seen = last.get(row.project_id)
    if (!seen || row.attempt > seen.attempt) last.set(row.project_id, row)
  }
  return [...last.values()]
}

/** The last notice of the ticket of a project run, or its outcome and
 *  outcome reason when the ticket has no notice. */
export function noticeText(
  row: Pick<ProjectRun, 'last_notice' | 'outcome' | 'outcome_reason'>,
): null | string {
  if (row.last_notice) return row.last_notice
  if (!row.outcome) return null
  return row.outcome_reason
    ? `${row.outcome}: ${row.outcome_reason}`
    : row.outcome
}

export function reasonText(reason: null | string): null | string {
  return reason ? (REASONS[reason] ?? reason) : null
}

/** A short text for the result of a project run. */
export function resultText(
  result: null | ProjectRunResult | undefined,
  dryRun: boolean,
): null | string {
  if (!result) return null
  if (result.pull_request_url) return 'Pull request opened'
  if (result.pushed_commit)
    return `Pushed ${result.pushed_commit.slice(0, 7)} to the default branch`
  if (dryRun && result.diff_stat) return `Would change: ${result.diff_stat}`
  if (result.no_change) return 'No change'
  return result.detail ?? null
}

/** "All projects", "Type: api", "3 projects", or the repository URL. */
export function targetLabel(target: SwarmRun['target']): string {
  if (target.all_projects) return 'All projects'
  if (typeof target.project_type === 'string')
    return `Type: ${target.project_type}`
  if (typeof target.repository_url === 'string') return target.repository_url
  const ids = Array.isArray(target.project_ids) ? target.project_ids : []
  return plural(ids.length, { one: '# project', other: '# projects' })
}

import type { BadgeProps } from '@/components/ui/badge'

import type { ProjectRun, SwarmRun, SwarmRunState } from './types'

type Variant = NonNullable<BadgeProps['variant']>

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
  pull_request_url?: null | string
  pushed_commit?: null | string
  result?: string
}

/**
 * What a definition can do, for the start dialog (design 3): the same
 * list as the activation confirmation.
 */
export function capabilities(definition: Record<string, unknown>): string[] {
  const actions = Array.isArray(definition.actions)
    ? (definition.actions as { type?: string }[])
    : []
  const count = (type: string) =>
    actions.filter((a) => (a.type ?? 'callable') === type).length
  const git = (definition.git ?? {}) as { clone?: boolean }
  const github = (definition.github ?? {}) as { create_pull_request?: boolean }
  const clones = git.clone !== false
  const lines: string[] = []
  if (count('shell')) lines.push('Runs shell commands')
  if (count('callable')) lines.push('Runs Python callables')
  const prompts = count('claude')
  if (prompts)
    lines.push(`Runs ${prompts} Claude ${prompts === 1 ? 'prompt' : 'prompts'}`)
  if (clones && github.create_pull_request === false)
    lines.push('Pushes to the default branch with no review')
  else if (clones) lines.push('Opens pull requests')
  if (count('imbi')) lines.push('Writes to the Imbi API')
  if (count('jira')) lines.push('Creates Jira tickets')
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

/** Whether the definition pushes to the default branch (D6). */
export function pushesDefaultBranch(
  definition: Record<string, unknown>,
): boolean {
  return capabilities(definition).includes(
    'Pushes to the default branch with no review',
  )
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

/** The project runs that "Retry failed" starts again. */
export function retryable(counts: Record<string, number>): number {
  return countOf(counts, ['failed', 'interrupted'])
}

/** "All projects", "Type: api", "3 projects", or the repository URL. */
export function targetLabel(target: SwarmRun['target']): string {
  if (target.all_projects) return 'All projects'
  if (typeof target.project_type === 'string')
    return `Type: ${target.project_type}`
  if (typeof target.repository_url === 'string') return target.repository_url
  const ids = Array.isArray(target.project_ids) ? target.project_ids : []
  return ids.length === 1 ? '1 project' : `${ids.length} projects`
}

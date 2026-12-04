import { agentsPath } from '@/components/agents/agentsNav'
import { isRecord } from '@/lib/json'

import { NO_MATCH } from './conditions'
import { portsOf, type StepTypes } from './graph'
import type {
  OrgRunCount,
  RunStatus,
  StepRun,
  StepRunStatus,
  TestRunResult,
  WorkflowGraph,
} from './types'

// Pure helpers for runs and test runs (ADR 0021). The panel and the
// inspector show both through one shape, `StepResult`.

type BadgeVariant = 'danger' | 'info' | 'neutral' | 'success' | 'warning'

export const STATUS: Record<
  RunStatus | StepRunStatus,
  { label: string; variant: BadgeVariant }
> = {
  cancelled: { label: 'Cancelled', variant: 'neutral' },
  failed: { label: 'Failed', variant: 'danger' },
  pending: { label: 'Pending', variant: 'neutral' },
  queued: { label: 'Queued', variant: 'neutral' },
  running: { label: 'Running', variant: 'info' },
  skipped: { label: 'Skipped', variant: 'neutral' },
  succeeded: { label: 'Succeeded', variant: 'success' },
  timed_out: { label: 'Timed out', variant: 'warning' },
}

/** The runs that failed with one reason. */
export interface FailureCause {
  count: number
  /** When the newest run with the reason started. */
  last: string
  outcome: null | string
  reason: string
  /** The failed steps, by title, with a count when there are more. */
  steps: string
  workflows: string[]
}

export interface ManualInput {
  name: string
  type: 'boolean' | 'number' | 'string' | 'text'
}

/** What one step of a run or a test run did. */
export interface StepResult {
  /** The name of the output that the step took, when it has names. */
  branch: null | string
  durationMs: null | number
  error: null | string
  input: null | Record<string, unknown>
  output: null | Record<string, unknown>
  status: StepRunStatus
}

/** The failed runs of a workflow. */
export interface WorkflowFailures {
  failed: number
  /** How many other reasons than the top one. */
  others: number
  top: string
  topCount: number
  /** Runs that were not skipped. */
  total: number
}

export function childRunPath(step: Pick<StepRun, 'child_run'>): null | string {
  const child = step.child_run
  return child
    ? agentsPath('workflows', child.workflow, 'runs', child.run_id)
    : null
}

/** The swarm run of a `run_swarm` step that ended, and its counts. */
export function swarmRun(
  step: Pick<StepRun, 'node_type' | 'output'>,
): null | { counts: string; path: string } {
  const out = step.output
  if (step.node_type !== 'run_swarm' || !out?.swarm || !out.run_id) return null
  const counts = SWARM_COUNTS.filter((name) => Number(out[name]) > 0)
    .map((name) => `${String(out[name])} ${name}`)
    .join(' · ')
  return {
    counts,
    path: agentsPath('swarms', String(out.swarm), 'runs', String(out.run_id)),
  }
}

const SWARM_COUNTS = [
  'succeeded',
  'failed',
  'skipped',
  'conflict',
  'interrupted',
  'cancelled',
]

/** The id of the earlier run that a skipped run repeats. */
export function duplicateOf(run: {
  duplicate_of: null | string
  status: RunStatus
}): null | string {
  return run.status === 'skipped' ? run.duplicate_of : null
}

export function durationMs(
  start: null | string | undefined,
  end: null | string | undefined,
): null | number {
  if (!start || !end) return null
  return Math.max(0, Date.parse(end) - Date.parse(start))
}

/** Failed runs grouped by reason, the most frequent first. */
export function failureCauses(counts: OrgRunCount[]): FailureCause[] {
  const found = new Map<
    string,
    FailureCause & { titles: Map<string, number> }
  >()
  for (const group of counts) {
    const reason = group.reason
    if (!reason) continue
    const cause = found.get(reason) ?? {
      count: 0,
      last: group.last,
      outcome: group.outcome ?? null,
      reason,
      steps: '',
      titles: new Map<string, number>(),
      workflows: [],
    }
    cause.count += group.count
    if (group.last > cause.last) {
      cause.last = group.last
      cause.outcome = group.outcome ?? null
    }
    if (!cause.workflows.includes(group.workflow_name)) {
      cause.workflows.push(group.workflow_name)
    }
    const title = group.title
    if (title) {
      cause.titles.set(title, (cause.titles.get(title) ?? 0) + group.count)
    }
    found.set(reason, cause)
  }
  return [...found.values()]
    .map(({ titles, ...cause }) => ({
      ...cause,
      steps: [...titles]
        .map(([title, n]) => (titles.size > 1 ? `${title} ×${n}` : title))
        .join(', '),
    }))
    .sort((a, b) => b.count - a.count || b.last.localeCompare(a.last))
}

/**
 * Why a run failed: the reason of the agent task of the failed step,
 * the error of the step, or the error of the run. `null` for a run
 * that did not fail.
 */
export function failureReason(run: {
  error: null | string
  failure?: null | { error: null | string; reason?: null | string }
  status: RunStatus
}): null | string {
  if (!isFailed(run.status)) return null
  return run.failure?.reason ?? run.failure?.error ?? run.error ?? run.status
}

export function formatDuration(ms: null | number): string {
  if (ms === null) return '—'
  if (ms < 1000) return `${ms} ms`
  const s = Math.round(ms / 1000)
  if (s < 60) return `${s} s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m} m ${s % 60} s`
  return `${Math.floor(m / 60)} h ${m % 60} m`
}

export const isFailed = (status: RunStatus) =>
  status === 'failed' || status === 'timed_out'

export const isOpen = (status: RunStatus) =>
  status === 'queued' || status === 'running'

/** The manual trigger with node id `id`, else the first one, and the
 * inputs that a run of it needs. */
export function manualTrigger(
  graph: WorkflowGraph,
  id?: null | string,
): null | { id: string; inputs: ManualInput[] } {
  const node = graph.nodes.find(
    (n) => n.type === 'manual' && (!id || n.id === id),
  )
  if (!node) return null
  const inputs = Array.isArray(node.params.inputs)
    ? (node.params.inputs as Partial<ManualInput>[])
    : []
  return {
    id: node.id,
    inputs: inputs
      .filter((i) => !!i.name)
      .map((i) => ({ name: i.name!, type: i.type ?? 'string' })),
  }
}

/** Who or what started a run. */
export function originLabel(run: {
  origin: Record<string, unknown>
  origin_id: string
  origin_kind: string
}): string {
  if (run.origin_kind === 'human') {
    return `Manual run by ${String(run.origin.user ?? run.origin_id)}`
  }
  if (run.origin_kind === 'service_account') {
    return `Manual run by ${run.origin_id}`
  }
  if (run.origin_kind === 'schedule') return 'Scheduled run'
  if (run.origin_kind === 'webhook') return 'Webhook run'
  if (run.origin_kind === 'workflow') {
    return `Started by workflow ${String(run.origin.parent_workflow ?? run.origin_id)}`
  }
  return run.origin_kind
}

export function parentRunPath(run: {
  origin: Record<string, unknown>
  origin_kind: string
}): null | string {
  const { parent_run_id: runId, parent_workflow: slug } = run.origin
  return run.origin_kind === 'workflow' &&
    typeof slug === 'string' &&
    typeof runId === 'string'
    ? agentsPath('workflows', slug, 'runs', runId)
    : null
}

/** The step results of a run, by node id. */
export function runResults(
  steps: StepRun[],
  graph: WorkflowGraph,
  types: StepTypes,
): Record<string, StepResult> {
  const nodes = Object.fromEntries(graph.nodes.map((n) => [n.id, n]))
  return Object.fromEntries(
    steps.map((step) => {
      const node = nodes[step.node_id]
      const ports = node ? portsOf(node, types) : []
      return [
        step.node_id,
        {
          branch: branchOf(step, ports),
          durationMs: durationMs(step.started_at, step.finished_at),
          error: step.error,
          input: step.input,
          output: step.output,
          status: step.status,
        },
      ]
    }),
  )
}

/**
 * The graph node of a step row. A step of one item of a For each step
 * has the row id `<node id>.<index>`.
 */
export function stepNodeId(rowId: string, nodeIds: Set<string>): string {
  const match = /^(.*)\.\d+$/.exec(rowId)
  return match && !nodeIds.has(rowId) && nodeIds.has(match[1])
    ? match[1]
    : rowId
}

/** The step results of a test run, by node id. Skipped nodes included. */
export function testResults(result: TestRunResult): Record<string, StepResult> {
  const found: Record<string, StepResult> = {}
  for (const id of result.skipped) {
    found[id] = {
      branch: null,
      durationMs: null,
      error: null,
      input: null,
      output: null,
      status: 'skipped',
    }
  }
  for (const step of result.steps) {
    found[step.node_id] = {
      branch: step.port_name || null,
      durationMs: null,
      error: null,
      input: null,
      output: step.output,
      status: 'succeeded',
    }
  }
  return found
}

const DAY_SECONDS = 86400

/** A dedupe window in days for the settings form. Empty: no limit. */
export function windowDays(seconds: null | number | undefined): string {
  return seconds ? String(seconds / DAY_SECONDS) : ''
}

/**
 * The dedupe window in seconds of what the form holds: `null` for an
 * empty field, `undefined` for a value that is not a positive number.
 */
export function windowSeconds(days: string): null | number | undefined {
  if (days.trim() === '') return null
  const value = Number(days)
  if (!(value > 0)) return undefined
  return Math.max(1, Math.round(value * DAY_SECONDS))
}

/** The failed runs of each workflow, by slug. Skipped runs not counted. */
export function workflowFailures(
  counts: OrgRunCount[],
): Record<string, WorkflowFailures> {
  // A Map: a slug such as `constructor` must not find an inherited value.
  const bySlug = new Map<string, OrgRunCount[]>()
  for (const group of counts) {
    if (group.status !== 'skipped') {
      const mine = bySlug.get(group.workflow_slug) ?? []
      mine.push(group)
      bySlug.set(group.workflow_slug, mine)
    }
  }
  // Prototype-free, so that a lookup by such a slug finds nothing.
  const found: Record<string, WorkflowFailures> = Object.create(null)
  for (const [slug, mine] of bySlug) {
    const causes = failureCauses(mine)
    if (causes.length === 0) continue
    found[slug] = {
      failed: causes.reduce((n, c) => n + c.count, 0),
      others: causes.length - 1,
      top: causes[0].reason,
      topCount: causes[0].count,
      total: mine.reduce((n, g) => n + g.count, 0),
    }
  }
  return found
}

/**
 * The port name a step took. A condition step in case mode records the
 * case it took, which stays right after the draft's cases are reordered.
 */
function branchOf(step: StepRun, ports: string[]): null | string {
  if (step.port === null) return null
  const recorded =
    step.node_type === 'condition' ? recordedCase(step.output) : null
  return recorded ?? (ports[step.port] || null)
}

function recordedCase(output: unknown): null | string {
  if (!isRecord(output) || !Array.isArray(output.cases)) return null
  if (output.cases.length === 0) return null
  return typeof output.case === 'string' ? output.case : NO_MATCH
}

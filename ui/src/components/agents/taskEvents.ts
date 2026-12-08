import {
  Boxes,
  CircleCheck,
  CornerDownRight,
  MessageSquare,
  PencilLine,
  Play,
  Rocket,
  Tag,
  Tags,
  Timer,
  Webhook,
  Workflow,
} from 'lucide-react'

import { isRecord } from '@/lib/json'
import type { TicketEvent, TicketListItem, TicketStatus } from '@/types'

// Pure helpers for the Tasks inbox and the task detail. The detail reads
// everything from the event log (ADR 0020), so the requests, the phase
// timeline, and the conversation timeline are folds over events.

export interface InboxGroup {
  id: InboxGroupId
  label: string
  tasks: TicketListItem[]
}

export type InboxGroupId = 'closed' | 'input' | 'paused' | 'queued' | 'running'

export interface PhaseSpan {
  at: string
  /** Milliseconds in the phase; the current phase counts up to `now`. */
  ms: number
  phase: string
}

export interface TaskRequestView {
  answer: null | string
  artifact_digests: null | string[]
  artifacts: unknown[]
  expires_at: null | string
  id: string
  kind: 'approval' | 'feedback'
  opened_at: string
  opened_by: null | string
  options: unknown[]
  resolved_at: null | string
  resolved_by: null | string
  status:
    | 'answered'
    | 'approved'
    | 'expired'
    | 'open'
    | 'rejected'
    | 'withdrawn'
  title: string
  why: null | string
}

export const INBOX_GROUPS: { id: InboxGroupId; label: string }[] = [
  { id: 'input', label: 'Human input required' },
  { id: 'running', label: 'Running' },
  { id: 'paused', label: 'Paused' },
  { id: 'queued', label: 'Queued' },
  { id: 'closed', label: 'Recently closed' },
]

// A ticket that has not started (`held`, `open`) is queued; a person
// ticket in work (`in_progress`) is running. The API groups them the same.
const GROUP_OF: Record<TicketStatus, InboxGroupId> = {
  blocked: 'input',
  closed: 'closed',
  held: 'queued',
  in_progress: 'running',
  needs_review: 'input',
  open: 'queued',
  paused: 'paused',
  queued: 'queued',
  running: 'running',
}

type Holder = { agent_id?: null | string; assignee?: null | string }

/** Who works a ticket: its person, or its agent by `nameOf` (ADR 0028). */
export function assigneeOf(
  task: Holder,
  nameOf: (id: string) => string,
): string {
  if (task.assignee) return task.assignee
  return task.agent_id ? nameOf(task.agent_id) : 'Unassigned'
}

/**
 * The inbox group of a task. A task that waits on a person (it has
 * `blocked_since`: it is not closed and a request is open) needs human
 * input whatever its status, also when it is paused.
 */
export function groupOf(task: TicketListItem): InboxGroupId {
  return task.blocked_since ? 'input' : GROUP_OF[task.status]
}

/** What started a task, by origin kind. */
export const TRIGGERS = {
  deployment_recorded: { icon: Rocket, label: 'Deployment recorded' },
  human: { icon: Play, label: 'Manual' },
  release_recorded: { icon: Tag, label: 'Release recorded' },
  schedule: { icon: Timer, label: 'Schedule' },
  service_account: { icon: Play, label: 'Service account' },
  swarm_run: { icon: Boxes, label: 'Swarm run' },
  task: { icon: CornerDownRight, label: 'Delegation' },
  // The retired closed-ticket trigger; old tickets keep the kind.
  task_completed: { icon: CircleCheck, label: 'Ticket closed' },
  // The ADR 0028 name of `task`.
  ticket: { icon: CornerDownRight, label: 'Delegation' },
  // The ADR 0028 name of `task_completed`.
  ticket_closed: { icon: CircleCheck, label: 'Ticket closed' },
  ticket_commented: { icon: MessageSquare, label: 'Ticket commented' },
  ticket_fields_changed: { icon: PencilLine, label: 'Ticket fields changed' },
  ticket_labels_changed: { icon: Tags, label: 'Ticket labels changed' },
  ticket_state_changed: { icon: CircleCheck, label: 'Ticket state changed' },
  webhook: { icon: Webhook, label: 'Webhook' },
  workflow: { icon: Workflow, label: 'Workflow' },
} as const

const OUTCOME_LABELS: Record<string, string> = {
  cancelled_by_human: 'Cancelled',
  done_acted: 'Completed',
  done_nothing_to_act_on: 'Nothing to do',
  exceeded_ceiling: 'Over budget',
  failed_at_gate: 'Failed',
  failed_external: 'Failed',
  interrupted_by_operator: 'Interrupted',
  no_reason_to_run: 'Not needed',
  partial_capped: 'Partly done',
  refused_rate_ceiling: 'Refused',
  request_expired: 'Request expired',
  superseded: 'Superseded',
  suppressed_duplicate: 'Duplicate',
  unhandled_no_actor: 'Unhandled',
  unmapped_subject: 'Unmapped',
}

/** The first event of a task; `task.created` is its old name (ADR 0028). */
export function isCreated(e: null | TicketEvent | undefined): boolean {
  return e?.type === 'task.created' || e?.type === 'ticket.created'
}

const STATUS_LABELS: Record<TicketStatus, string> = {
  blocked: 'Needs input',
  closed: 'Closed',
  held: 'Held',
  in_progress: 'In progress',
  needs_review: 'Needs review',
  open: 'Open',
  paused: 'Paused',
  queued: 'Queued',
  running: 'Running',
}

/**
 * The version of the agent that wrote an event, or null when its actor
 * did not hold the task then. A hand-off to a person clears the agent of
 * the task, so the next change of assignee holds the version.
 */
export function agentVersions(
  events: readonly TicketEvent[],
  task: { agent_id?: null | string; agent_version?: null | number },
): (e: TicketEvent) => null | number {
  const changes = events.flatMap((e) => {
    const from = assigneeBefore(e)
    return from === undefined ? [] : [{ from, seq: e.seq }]
  })
  return (e) => {
    const holder = changes.find((c) => c.seq > e.seq)?.from ?? task
    return isRecord(holder) &&
      holder.agent_id === e.actor_id &&
      typeof holder.agent_version === 'number'
      ? holder.agent_version
      : null
  }
}

/**
 * The latest `check.reported` event of each check, by `payload.name`,
 * in the order each check first reported (J2).
 */
export function checksFrom(events: TicketEvent[]): TicketEvent[] {
  const byName = new Map<string, TicketEvent>()
  for (const e of events)
    if (e.type === 'check.reported') byName.set(String(e.payload.name), e)
  return [...byName.values()]
}

/** `$0.19`, `<$0.01`. */
export function formatCost(cost: number): string {
  return cost < 0.01 ? '<$0.01' : `$${cost.toFixed(2)}`
}

/** `9m 12s`, `2h 4m`, `3d 2h`: the two largest units. */
export function formatElapsed(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000))
  const units: [string, number][] = [
    ['d', Math.floor(s / 86400)],
    ['h', Math.floor(s / 3600) % 24],
    ['m', Math.floor(s / 60) % 60],
    ['s', s % 60],
  ]
  const first = units.findIndex(([, n]) => n > 0)
  if (first === -1) return '0s'
  return units
    .slice(first, first + 2)
    .filter(([, n]) => n > 0)
    .map(([u, n]) => `${n}${u}`)
    .join(' ')
}

/** `412k`, `1.2M`. */
export function formatTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`
  if (n >= 1000) return `${Math.round(n / 1000)}k`
  return String(n)
}

/**
 * The inbox groups that have tasks, in order. The tasks that wait on a
 * person are oldest block first (O2); the closed group is newest close first; the
 * others keep the list order (newest first).
 */
export function groupTasks(tasks: TicketListItem[]): InboxGroup[] {
  const time = (value: null | string | undefined) =>
    value ? Date.parse(value) : 0
  return INBOX_GROUPS.map(({ id, label }) => {
    const members = tasks.filter((t) => groupOf(t) === id)
    if (id === 'input')
      members.sort((a, b) => time(a.blocked_since) - time(b.blocked_since))
    if (id === 'closed')
      members.sort((a, b) => time(b.closed_at) - time(a.closed_at))
    return { id, label, tasks: members }
  }).filter((g) => g.tasks.length > 0)
}

/** A closed task that did not reach its goal. */
export function isFailed(task: {
  outcome?: null | string
  status: TicketStatus
}): boolean {
  return (
    task.status === 'closed' &&
    (!!task.outcome?.startsWith('failed_') ||
      task.outcome === 'exceeded_ceiling' ||
      task.outcome === 'request_expired')
  )
}

/** A person ticket that nobody has: no person and no agent. */
export function isUnassigned(task: Holder): boolean {
  return !task.assignee && !task.agent_id
}

/** The phases of a task in order, with the time spent in each (F7). */
export function phaseTimeline(events: TicketEvent[], end: number): PhaseSpan[] {
  const changes = events.filter(
    (e) => e.type === 'phase.changed' && typeof e.payload.phase === 'string',
  )
  return changes.map((e, i) => {
    const until = i + 1 < changes.length ? Date.parse(changes[i + 1].at) : end
    return {
      at: e.at,
      ms: Math.max(0, until - Date.parse(e.at)),
      phase: e.payload.phase as string,
    }
  })
}

/**
 * The requests of a task, oldest first, from `request.opened`,
 * `request.resolved`, `request.expired`, and `request.withdrawn` events. A request past its
 * `expires_at` is expired even before an event says so.
 */
export function requestsFrom(
  events: TicketEvent[],
  now: number,
): TaskRequestView[] {
  const byId = new Map<string, TaskRequestView>()
  for (const e of events) {
    const p = e.payload
    const id = String(p.request_id ?? '')
    const known = byId.get(id)
    if (e.type === 'request.opened') {
      byId.set(id, {
        answer: null,
        artifact_digests: (p.artifact_digests as null | string[]) ?? null,
        artifacts: (p.artifacts as unknown[]) ?? [],
        expires_at: (p.expires_at as null | string) ?? null,
        id,
        kind: p.kind === 'approval' ? 'approval' : 'feedback',
        opened_at: e.at,
        opened_by: e.actor_id ?? null,
        options: (p.options as unknown[]) ?? [],
        resolved_at: null,
        resolved_by: null,
        status: 'open',
        title: String(p.title ?? ''),
        why: (p.why as null | string) ?? null,
      })
    } else if (e.type === 'request.resolved' && known) {
      known.status = p.status as TaskRequestView['status']
      known.resolved_by = (p.resolved_by as null | string) ?? e.actor_id ?? null
      known.resolved_at = e.at
      known.answer = (p.answer as null | string) ?? null
    } else if (e.type === 'request.expired' && known) {
      known.status = 'expired'
    } else if (e.type === 'request.withdrawn' && known) {
      known.status = 'withdrawn'
    }
  }
  const requests = [...byId.values()]
  for (const r of requests) {
    if (r.status === 'open' && r.expires_at && Date.parse(r.expires_at) <= now)
      r.status = 'expired'
  }
  return requests
}

/** The badge text of a task: its outcome when closed, else its status. */
export function statusLabel(task: {
  outcome?: null | string
  status: TicketStatus
}): string {
  if (task.status === 'closed' && task.outcome)
    return OUTCOME_LABELS[task.outcome] ?? task.outcome
  return STATUS_LABELS[task.status]
}

/** The badge variant of a task. */
export function statusVariant(task: {
  outcome?: null | string
  status: TicketStatus
}): 'danger' | 'info' | 'neutral' | 'success' | 'warning' {
  if (task.status === 'blocked' || task.status === 'needs_review')
    return 'warning'
  if (task.status === 'running') return 'info'
  if (task.status !== 'closed') return 'neutral'
  if (task.outcome?.startsWith('done_')) return 'success'
  if (isFailed(task)) return 'danger'
  return 'neutral'
}

/** The assignee before a `handed_off`, or a `reopened` that changed it. */
function assigneeBefore(e: TicketEvent): unknown {
  if (e.type === 'handed_off') return e.payload.from
  if (e.type === 'reopened' && isRecord(e.payload.assignee))
    return e.payload.assignee.from
  return undefined
}

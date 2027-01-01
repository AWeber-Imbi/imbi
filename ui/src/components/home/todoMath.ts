/** Pure helpers of the Home › To do tab. */
import { ApiError } from '@/api/client'
import { errorMessage } from '@/components/agents/taskQueries'
import { labelOf } from '@/components/initiatives/initiativeData'
import { plural } from '@/lib/plural'
import type {
  TicketListItem,
  TicketTodo,
  TicketTodoItem,
  TodoProposal,
} from '@/types'

/** The action of a row: of a ticket, or ``decide`` of a PM proposal. */
export type Stage = NonNullable<TodoRow['stage']>

/** One row of To do. */
export type TodoRow = TicketTodoItem | TodoProposal

/** What the wait of a row is measured by. A proposal has no priority. */
type Timed = {
  priority?: string
  target_hours?: null | number
  waited_hours: number
}

export const STAGES: Record<Stage, { color: string; label: string }> = {
  answer: { color: 'var(--color-status-implementing-dot)', label: 'Answer' },
  decide: { color: 'var(--color-status-review-dot)', label: 'Decide' },
  go_no_go: { color: 'var(--color-status-feedback-dot)', label: 'Go / no-go' },
  held: { color: 'var(--color-status-failed-dot)', label: 'Held' },
  merge: { color: 'var(--text-color-amber-text-mid)', label: 'Merge · you' },
  review: { color: 'var(--color-status-review-dot)', label: 'Review' },
  ship: { color: 'var(--ds-text-info)', label: 'Ship' },
  verify: { color: 'var(--text-color-amber-text-mid)', label: 'Verify · you' },
}

/**
 * The actions of the filters, in the server order. Verify and Merge (a
 * person handoff that came back) show only when a row has them.
 */
export const STAGE_ORDER: Stage[] = [
  'answer',
  'decide',
  'review',
  'verify',
  'merge',
  'ship',
  'go_no_go',
]

export type HandedOffGroup = 'Coming back' | 'In flight' | 'Waiting'

export interface PromoteStep {
  tag: null | string
  to: string
  toName: string
}

/** "45m", "17h", "89d". */
export function formatWait(hours: number): string {
  if (hours < 1) return `${Math.max(0, Math.round(hours * 60))}m`
  if (hours < 48) return `${Math.round(hours)}h`
  return `${Math.round(hours / 24)}d`
}

/** formatWait in words: "45 minutes", "1 hour", "89 days". */
export function formatWaitLong(hours: number): string {
  const minutes = Math.max(1, Math.round(hours * 60))
  if (minutes < 60)
    return plural(minutes, { one: '# minute', other: '# minutes' })
  const whole = Math.round(hours)
  return whole < 48
    ? plural(whole, { one: '# hour', other: '# hours' })
    : plural(Math.round(hours / 24), { one: '# day', other: '# days' })
}

/**
 * The user's handed-off tickets (the server filters them) that are not
 * in To do, grouped: agents at work (In flight), people who hand it back to
 * the user to verify or merge (Coming back), and the other people
 * (Waiting).
 */
export function handedOff(
  tickets: TicketListItem[],
  todo: Set<string>,
): { group: HandedOffGroup; ticket: TicketListItem }[] {
  const group = (t: TicketListItem): HandedOffGroup =>
    t.assignee_kind === 'agent'
      ? 'In flight'
      : t.return_step
        ? 'Coming back'
        : 'Waiting'
  const order: HandedOffGroup[] = ['In flight', 'Coming back', 'Waiting']
  return tickets
    .filter((t) => !todo.has(t.short_id))
    .map((ticket) => ({ group: group(ticket), ticket }))
    .sort((a, b) => order.indexOf(a.group) - order.indexOf(b.group))
}

/**
 * Who handed the ticket to the user: "you", the display name or the email
 * local part of a person, "Imbi" for a workflow or Imbi itself, else the
 * actor id (an agent or a service account). Null without a hand-off.
 */
export function handoffBy(
  t: TicketTodoItem,
  me: string,
  displayNames?: Map<string, string>,
): null | string {
  const by = t.handoff?.by
  if (!by) return null
  if (t.handoff?.by_kind === 'human') {
    if (by.toLowerCase() === me) return 'you'
    return displayNames?.get(by) ?? by.split('@')[0]
  }
  if (by === 'imbi-workflows' || by === 'imbi') return 'Imbi'
  return by
}

/** "from Jenn F · Dec 14", or null without a hand-off. */
export function handoffLine(
  t: TicketTodoItem,
  me: string,
  displayNames?: Map<string, string>,
): null | string {
  const who = handoffBy(t, me, displayNames)
  if (!who) return null
  const at = t.handoff?.at
  const day = at
    ? new Date(at).toLocaleDateString('en-US', {
        day: 'numeric',
        month: 'short',
      })
    : null
  return day ? `from ${who} · ${day}` : `from ${who}`
}

/** Waited at or past the target of its action. */
export function isLate(t: Timed): boolean {
  return t.target_hours != null && t.waited_hours >= t.target_hours
}

export function isProposal(row: TodoRow): row is TodoProposal {
  return row.stage === 'decide'
}

export function isUrgent(t: Timed): boolean {
  return t.priority === 'urgent'
}

/** The log bar width (px) of a wait, 64 at 100 days. */
export function logWidth(hours: number): number {
  const w = (64 * Math.log10(1 + Math.max(0, hours))) / Math.log10(2401)
  return Math.min(64, Math.round(w))
}

/**
 * Tickets (in server order, none held) with the proposals mixed in by
 * score, most first. On a tie the ticket comes first.
 */
export function mixRows(
  tickets: TicketTodoItem[],
  proposals: TodoProposal[],
): TodoRow[] {
  return [...tickets, ...proposals].sort(
    (a, b) => (b.score ?? 0) - (a.score ?? 0),
  )
}

/** "urgent", "3× its target", "within target", or "" (held). */
export function overLabel(t: Timed): string {
  if (isUrgent(t)) return 'urgent'
  if (t.target_hours == null) return ''
  return isLate(t)
    ? `${Math.round(t.waited_hours / t.target_hours)}× its target`
    : 'within target'
}

/** "Promote v1.2.0 to staging", or "Waiting for a release". */
export function promoteLabel(step: PromoteStep): string {
  return step.tag
    ? `Promote ${step.tag} to ${step.toName.toLowerCase()}`
    : 'Waiting for a release'
}

/**
 * The next promotion of a ship row: the release of the latest merged
 * pull request (null until it is released) to the first environment, in
 * pipeline order, that does not run the change. Null when every
 * environment runs it.
 */
export function promoteStep(t: TicketTodoItem): null | PromoteStep {
  const target = t.track.find((e) => !e.has_change)
  if (!target) return null
  const latest = t.pull_requests
    .filter((p) => p.state === 'merged')
    .sort((a, b) => (b.merged_at ?? '').localeCompare(a.merged_at ?? ''))[0]
  return {
    tag: latest?.release_version ?? null,
    to: target.slug,
    toName: target.name,
  }
}

/** The step a person handoff comes back to the owner for. */
export function returnLabel(step?: null | string): null | string {
  if (step === 'verify') return 'Verify · you'
  if (step === 'merge') return 'Merge · you'
  return null
}

/** The targets line: "answer 4 hours · review 1 day · …". */
export function targetsLine(targets: TicketTodo['targets']): string {
  const span = (h: number) =>
    h % 24 === 0
      ? plural(h / 24, { one: '# day', other: '# days' })
      : plural(h, { one: '# hour', other: '# hours' })
  return [
    `answer / decide ${span(targets.answer)}`,
    `review ${span(targets.review)}`,
    `ship ${span(targets.ship)}`,
    `go / no-go ${span(targets.go_no_go)}`,
    // The level of the initiative multiplies the target.
    ...Object.entries(targets.by_level ?? {})
      .filter(([, factor]) => factor !== 1)
      .map(([level, factor]) => `${level} level ×${factor}`),
  ].join(' · ')
}

/**
 * The "what to do" sentence of a row: the note of the hand-off that gave
 * the ticket to the user, else a sentence for its stage.
 */
export function todoLine(t: TicketTodoItem): string {
  const note = t.handoff?.note?.trim()
  if (note) return note
  const days = Math.round(t.waited_hours / 24)
  const waits =
    t.dependents > 0
      ? ` ${plural(t.dependents, { one: '# ticket waits', other: '# tickets wait' })} on it.`
      : ''
  switch (t.stage) {
    case 'answer':
      return t.request_title ?? 'A question waits on your answer.'
    case 'go_no_go':
      return `Waiting ${formatWait(t.waited_hours)}, never ranked.${waits}`
    case 'held':
      return 'A prerequisite closed without releasing it.'
    case 'merge':
      return 'It came back to you to merge. Merge it, then close the ticket.'
    case 'review':
      return t.process_stage
        ? `It waits for you in the stage ${labelOf(t.process_stage)}.`
        : 'The work is back with you. Review the result.'
    case 'ship': {
      const step = promoteStep(t)
      return (
        `Merged ${plural(days, { one: '# day', other: '# days' })} ago and not in production.` +
        (step ? ` ${promoteLabel(step)}.` : '') +
        waits
      )
    }
    case 'verify':
      return 'It came back to you to verify. Check the result, then close it.'
  }
}

/** "Urgent", "Urgent, and 2 waiting on it", or "" when not urgent. */
export function urgentLabel(t: TicketTodoItem): string {
  if (!isUrgent(t)) return ''
  return t.dependents ? `Urgent, and ${t.dependents} waiting on it` : 'Urgent'
}

const PRIORITY_RANK: Record<string, number> = {
  high: 1,
  low: 3,
  normal: 2,
  urgent: 0,
}

/**
 * The default slot of a ticket in a ranked backlog: after the last
 * ticket of the same or a higher priority. 0 is first.
 */
export function defaultSlot(
  backlog: { priority: string }[],
  priority: string,
): number {
  const mine = PRIORITY_RANK[priority] ?? 2
  let slot = 0
  backlog.forEach((t, i) => {
    if ((PRIORITY_RANK[t.priority] ?? 2) <= mine) slot = i + 1
  })
  return slot
}

/** "Nudged" text after a nudge, or why Imbi refused it. */
export function nudgeMessage(error: Error): string {
  if (error instanceof ApiError && error.status === 429) {
    // `get` gives null without the header, and Number(null) is 0.
    const header = error.headers?.get('Retry-After')
    const seconds = header == null ? NaN : Number(header)
    const hours = Math.max(1, Math.ceil(seconds / 3600))
    return Number.isFinite(seconds)
      ? `Nudged; you can nudge again in ${hours} h`
      : 'Nudged recently'
  }
  return errorMessage(error)
}

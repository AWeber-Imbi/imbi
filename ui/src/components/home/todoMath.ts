/** Pure helpers of the Home › To do tab. */
import { ApiError } from '@/api/client'
import { errorMessage } from '@/components/agents/taskQueries'
import type { TicketListItem, TicketTodo, TicketTodoItem } from '@/types'

export type Stage = TicketTodoItem['stage']

export const STAGES: Record<Stage, { color: string; label: string }> = {
  answer: { color: '#7f77dd', label: 'Answer' },
  go_no_go: { color: '#ef9f27', label: 'Go / no-go' },
  held: { color: '#e24b4a', label: 'Held' },
  merge: { color: '#ba7517', label: 'Merge · you' },
  review: { color: '#639922', label: 'Review' },
  ship: { color: 'var(--ds-text-info)', label: 'Ship' },
  verify: { color: '#ba7517', label: 'Verify · you' },
}

/**
 * The stages of the filters, in the server order. Verify and Merge (a
 * person handoff that came back) show only when a row has them.
 */
export const STAGE_ORDER: Stage[] = [
  'answer',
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

/**
 * The open tickets the user owns that someone or something else has
 * now, grouped: agents at work (In flight), people who hand it back to
 * the user to verify or merge (Coming back), and the other people
 * (Waiting).
 */
export function handedOff(
  tickets: TicketListItem[],
  me: string,
  todo: Set<string>,
): { group: HandedOffGroup; ticket: TicketListItem }[] {
  const mine = (e?: null | string) => !!e && e.toLowerCase() === me
  const group = (t: TicketListItem): HandedOffGroup =>
    t.assignee_kind === 'agent'
      ? 'In flight'
      : t.return_step
        ? 'Coming back'
        : 'Waiting'
  const order: HandedOffGroup[] = ['In flight', 'Coming back', 'Waiting']
  return tickets
    .filter(
      (t) =>
        t.status !== 'closed' &&
        mine(t.owner) &&
        !todo.has(t.short_id) &&
        (t.assignee_kind === 'agent' || (!!t.assignee && !mine(t.assignee))),
    )
    .map((ticket) => ({ group: group(ticket), ticket }))
    .sort((a, b) => order.indexOf(a.group) - order.indexOf(b.group))
}

/** Waited at or past the target of its stage. */
export function isLate(t: TicketTodoItem): boolean {
  return t.target_hours != null && t.waited_hours >= t.target_hours
}

export function isUrgent(t: TicketTodoItem): boolean {
  return t.priority === 'urgent'
}

/** The log bar width (px) of a wait, 64 at 100 days. */
export function logWidth(hours: number): number {
  const w = (64 * Math.log10(1 + Math.max(0, hours))) / Math.log10(2401)
  return Math.min(64, Math.round(w))
}

/** "urgent", "3× its target", "within target", or "" (held). */
export function overLabel(t: TicketTodoItem): string {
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
      ? `${h / 24} ${h === 24 ? 'day' : 'days'}`
      : `${h} ${h === 1 ? 'hour' : 'hours'}`
  return [
    `answer ${span(targets.answer)}`,
    `review ${span(targets.review)}`,
    `ship ${span(targets.ship)}`,
    `go / no-go ${span(targets.go_no_go)}`,
  ].join(' · ')
}

/** The "what to do" sentence of a row. */
export function todoLine(t: TicketTodoItem): string {
  const days = Math.round(t.waited_hours / 24)
  const waits =
    t.dependents > 0
      ? ` ${t.dependents} ${t.dependents === 1 ? 'ticket waits' : 'tickets wait'} on it.`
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
      return 'The work is back with you. Review the result.'
    case 'ship': {
      const step = promoteStep(t)
      return (
        `Merged ${days} ${days === 1 ? 'day' : 'days'} ago and not in production.` +
        (step ? ` ${promoteLabel(step)}.` : '') +
        waits
      )
    }
    case 'verify':
      return 'It came back to you to verify. Check the result, then close it.'
  }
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

import { useCallback } from 'react'

import { FACTS } from '@/components/initiatives/stageTable'
import { isRecord } from '@/lib/json'
import type { TicketEvent, TicketStatus } from '@/types'

import { useAgentList } from './agentQueries'
import { formatTokens, statusLabel, type TaskRequestView } from './taskEvents'
import { usePeople } from './ticketAttributes'

// Text for task log events, shared by the Conversation and Input
// required tabs.

export const RESOLVED: Record<TaskRequestView['status'], string> = {
  answered: 'Answered',
  approved: 'Approved',
  expired: 'Expired',
  open: 'Open',
  rejected: 'Rejected',
  withdrawn: 'Withdrawn',
}

/** The event types that can have a note of a person or an agent. */
const NOTED = new Set([
  'assignee.changed',
  'handed_off',
  'owner.changed',
  'stage.decided',
])

/** The note a person or agent left with a hand-off or a decision, if any. */
export function noteOf(e: TicketEvent): null | string {
  const note = e.payload.note
  return NOTED.has(e.type) && typeof note === 'string' && note.trim()
    ? note.trim()
    : null
}

/**
 * One line for an event that is not a turn. `nameOf` names a person or
 * an agent by email or id; without it the id shows.
 */
export function systemText(
  e: TicketEvent,
  nameOf: (id: string) => string = (id) => id,
): string {
  const p = e.payload
  switch (e.type) {
    case 'assignee.changed':
      return p.to ? `Assigned to ${nameOf(String(p.to))}` : 'Unassigned'
    case 'attachment.added':
      return `File attached: ${String(p.filename)}`
    case 'attachment.removed':
      return `File removed: ${String(p.filename)}`
    case 'check.reported':
      return `Check ${p.name}: ${p.timed_out ? 'no result in time' : (p.verdict ?? 'reported')}${p.value != null ? ` (${typeof p.value === 'string' ? p.value : JSON.stringify(p.value)})` : ''}`
    case 'child.created':
      return `Ticket ${p.child} created under this ticket`
    case 'control.changed':
      return `Control ${p.from} → ${p.to} by ${e.actor_id ?? 'system'}`
    case 'custom_fields.changed':
      return `Custom fields changed: ${listText(changedKeys(p.from, p.to))}`
    case 'dependency.added':
      return `Dependency added: ${p.dependent_short_id} waits on ${p.prerequisite_short_id}`
    case 'dependency.removed':
      return `Dependency removed: ${p.dependent_short_id} no longer waits on ${p.prerequisite_short_id}`
    case 'description.changed':
      return 'Description edited'
    case 'due_date.changed':
      return p.to ? `Due ${p.to}` : 'Due date removed'
    case 'egress.destination_pending':
      return `Network access pending: ${String(p.slug ?? p.name ?? p.hostname ?? 'a destination')}`
    case 'handed_off':
      return handOffText(p.from, p.to, nameOf)
    case 'initiative.changed':
      return p.to
        ? `Moved to initiative ${p.to}`
        : `Removed from initiative ${p.from}`
    case 'labels.changed':
      return `Labels: ${listText(p.to as string[] | undefined)}`
    case 'link.added':
      return `Link added: ${String(p.title ?? p.url)}`
    case 'link.removed':
      return `Link removed: ${String(p.title ?? p.url)}`
    case 'outcome.set':
      return `Closed as ${statusLabel({ outcome: String(p.outcome), status: 'closed' }).toLowerCase()}${p.reason ? `: ${String(p.reason).replace(/_/g, ' ')}` : ''}`
    case 'owner.changed':
      return p.to ? `Owner changed to ${nameOf(String(p.to))}` : 'Owner removed'
    case 'parent.changed':
      return p.to
        ? `Moved under ${p.to}`
        : p.from
          ? `Moved from ${p.from} to the root`
          : 'Parent changed'
    case 'phase.changed':
      return `Phase ${p.phase}`
    case 'priority.changed':
      return `Priority ${p.from} → ${p.to}`
    case 'project.associated':
      return `Linked to project ${String(p.project_slug ?? p.project_id)}`
    case 'project.dissociated':
      return `Unlinked from project ${String(p.project_slug ?? p.project_id)}`
    case 'rank.changed':
      return p.after
        ? `Moved in the backlog after ${p.after}`
        : 'Moved to the top of the backlog'
    case 'reopened':
      return `Reopened${p.reason ? `: ${p.reason}` : ''}`
    case 'request.opened':
      return `Asked for ${p.kind === 'approval' ? 'approval' : 'input'}: ${p.title}`
    case 'request.rerouted':
      return `Request given to ${p.answerer ? nameOf(String(p.answerer)) : 'the person on the ticket'}${p.reason ? `: ${p.reason}` : ''}`
    case 'request.resolved':
      return `${RESOLVED[p.status as TaskRequestView['status']] ?? p.status} by ${p.resolved_by ?? e.actor_id}`
    case 'roles.changed':
      return `Roles: ${listText(Object.entries(p.to ?? {}).map(([r, e]) => `${r} ${String(e)}`))}`
    case 'secret.resolution':
      return `Secret ${String(p.action ?? 'resolved')}: ${String(p.reference ?? p.purpose ?? '')}`
    case 'session.closed':
      return 'Session closed'
    case 'session.opened':
      return 'Session opened'
    case 'stage.check_failed':
      return checkFailedText(p)
    case 'stage.decided':
      return `${p.override ? 'Override: ' : ''}${p.decision === 'yes' ? 'Yes' : 'No'} to ${p.stage}`
    case 'stage.deploy_failed':
      return `The deployment to ${p.environment} failed`
    case 'stage.observed':
      return observedText(p)
    case 'stage.promotion':
      return promotionText(p)
    case 'state.changed':
      return stateText(String(p.from), String(p.to), p.reason)
    case 'task.created':
    case 'ticket.created':
      return p.parent ? `Ticket created under ${p.parent}` : 'Ticket created'
    case 'team.changed':
      return p.to ? 'Team changed' : 'Team removed'
    case 'title.changed':
      return `Title: ${String(p.to)}`
    case 'todos.updated':
      return 'Plan updated'
    case 'type.changed':
      return `Type ${p.from} → ${p.to}`
    case 'usage.reported':
      return `Usage ${p.model_id}: ${formatTokens(Number(p.tokens_in ?? 0))} in, ${formatTokens(Number(p.tokens_out ?? 0))} out${p.cost != null ? `, $${Number(p.cost).toFixed(2)}` : ''}`
    default:
      return words(e.type)
  }
}

/**
 * The name of an actor: an agent's name for an agent id, a person's
 * display name for an org member's email, other ids as they are.
 */
export function useActorName(orgSlug: string) {
  const { data: agents } = useAgentList(orgSlug)
  const { people } = usePeople(orgSlug)
  return useCallback(
    (id: null | string | undefined) => {
      if (!id) return 'Unknown'
      const agent = agents?.find((a) => a.id === id)
      const person = people.find((p) => p.email === id)
      return agent?.name || person?.display_name || id
    },
    [agents, people],
  )
}

const ROUTINE = new Set([
  'control_changed',
  'request_opened',
  'request_resolved',
  'session_closed',
  'session_opened',
])

/** The keys of two value maps whose values are not the same. */
function changedKeys(from: unknown, to: unknown): string[] {
  const a = (from ?? {}) as Record<string, unknown>
  const b = (to ?? {}) as Record<string, unknown>
  return [...new Set([...Object.keys(a), ...Object.keys(b)])]
    .filter((k) => JSON.stringify(a[k]) !== JSON.stringify(b[k]))
    .sort()
}

/** What Imbi did after checks failed in the environment of a promotion. */
function checkFailedText(p: TicketEvent['payload']): string {
  const names = ((p.checks ?? []) as { name?: unknown }[])
    .map((c) => String(c.name))
    .join(', ')
  const rollback =
    p.action === 'rollback' ? ` Imbi rolls back ${String(p.environment)}.` : ''
  const next = p.stopped
    ? ' Checks failed too many times, so a person decides.'
    : ` The ticket goes back to ${words(String(p.to))}.`
  return `Checks failed after the deploy to ${String(p.environment)}: ${names}.${rollback}${next}`
}

/** A hand-off to the one who holds the ticket only tells them its note. */
function handOffText(
  from: unknown,
  to: unknown,
  nameOf: (id: string) => string,
): string {
  const id = holderId(to)
  if (!id) return 'Handed off'
  const verb =
    holderId(from) === id &&
    isRecord(from) &&
    isRecord(to) &&
    from.kind === to.kind
      ? 'Reminded'
      : 'Handed to'
  return `${verb} ${nameOf(id)}`
}

/** One side of a `handed_off`: a person or an agent. */
function holderId(side: unknown): null | string {
  if (!isRecord(side)) return null
  const id = side.kind === 'agent' ? side.agent_id : side.assignee
  return typeof id === 'string' && id ? id : null
}

function listText(values: string[] | undefined): string {
  return values?.length ? values.join(', ') : 'none'
}

/** Where a fact moved a ticket, or would move it. */
function observedText(p: TicketEvent['payload']): string {
  const [kind, env] = String(p.fact).split(':')
  const fact = p.fallback
    ? 'the stage does not apply to its projects'
    : FACTS[kind as keyof typeof FACTS] + (env ? ` to ${env}` : '')
  const gates = ((p.gates ?? []) as string[]).join(', ')
  const only = p.record_only ? '. Only recorded' : ''
  if (p.rollback)
    return `${words(String(p.from ?? 'start'))} → ${words(String(p.to))}: a rollback, ${fact.replace('is ', 'is not ')} now${only}`
  return [
    `${words(String(p.from ?? 'start'))} → ${p.to ? words(String(p.to)) : 'the end'}: ${fact}`,
    gates && `. No decision yet for ${gates}`,
    only,
  ]
    .filter(Boolean)
    .join('')
}

/** What became of the promotion that a stage asks Imbi for. */
function promotionText(p: TicketEvent['payload']): string {
  const sha = String(p.sha).slice(0, 7)
  // A promotion with no environment cuts a release.
  const what = p.environment
    ? `promotion to ${String(p.environment)}`
    : 'release'
  const reason = p.reason ? `: ${String(p.reason)}` : ''
  switch (p.status) {
    case 'declined':
      return `The review agent declined the ${what}, so a person must ship it${reason}`
    case 'held':
      return `The ${what} waits${reason}`
    case 'queued':
      return p.environment
        ? `Imbi promotes ${sha} from ${String(p.from_environment)} to ${String(p.environment)}`
        : `Imbi releases ${sha}`
    case 'refused':
      return `The ${what} was refused${reason}`
    case 'reviewing':
      return `An agent reviews ${sha} before Imbi ships it`
    default:
      return `The ${what} failed${reason}`
  }
}

function stateText(from: string, to: string, reason: unknown): string {
  const why =
    reason && !ROUTINE.has(String(reason))
      ? `: ${String(reason).replace(/_/g, ' ')}`
      : ''
  return `${stateWord(from, to)}${why}`
}

function stateWord(from: string, to: string): string {
  if (to === 'running') return from === 'queued' ? 'Started' : 'Resumed'
  if (to === 'paused') return 'Paused'
  if (to === 'blocked') return 'Waiting for input'
  if (to === 'queued') return 'Queued'
  if (to === 'closed') return 'Stopped'
  return (
    statusLabel({ status: to as TicketStatus }) ?? `Moved from ${from} to ${to}`
  )
}

function words(type: string): string {
  const text = type.replace(/[._]+/g, ' ').trim()
  return text.charAt(0).toUpperCase() + text.slice(1)
}

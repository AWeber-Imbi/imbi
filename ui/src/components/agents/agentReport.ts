import type { TicketEvent } from '@/types'

import { joinParts } from './taskTimeline'

export interface AgentReport {
  at: string
  body: string
}

/** The harness tool with which an agent reports how its work ended. */
const REPORT_OUTCOME = 'mcp__imbi__report_outcome'

/**
 * What the agent said when it last stopped work, or null when no session
 * that ended has a report. In order of preference, per session: the note
 * of its `hand_off`, the `summary` of its last `report_outcome`, and its
 * last text turn (an agent that gives no summary). A session in progress
 * does not count: its last text is not a report yet.
 */
export function agentReport(events: TicketEvent[]): AgentReport | null {
  let report: AgentReport | null = null
  let summary: AgentReport | null = null
  let text: AgentReport | null = null
  let note: AgentReport | null = null
  for (const e of joinParts(events)) {
    const p = e.payload
    // The system closes the session of a lost runner.
    if (e.type === 'session.opened') {
      summary = null
      text = null
    } else if (e.type === 'session.closed') {
      report = summary ?? text ?? report
    } else if (e.actor_kind !== 'agent') {
      continue
    } else if (e.type === 'turn' && (p.kind ?? 'text') === 'text') {
      // A turn with no kind is text (an older client).
      text = reportOf(e, p.body) ?? text
    } else if (
      e.type === 'tool.called' &&
      p.tool === REPORT_OUTCOME &&
      !p.is_error
    ) {
      // The last report wins, also when it has no summary.
      summary = reportOf(e, (p.arguments as { summary?: unknown })?.summary)
    } else if (e.type === 'handed_off') {
      note = reportOf(e, p.note)
    } else if (e.type === 'state.changed' && p.reason === 'handed_off') {
      // The agent called `hand_off`. For `review_requested`, Imbi made
      // the handoff, and its note is only the outcome reason.
      report = note ?? report
    }
  }
  return report
}

function reportOf(e: TicketEvent, body: unknown): AgentReport | null {
  return typeof body === 'string' && body.trim() ? { at: e.at, body } : null
}

import type { ErrorDetail, ErrorEvent, ErrorFrame } from '@/api/errors'
import type { Priority } from '@/components/agents/priority'
import type { TicketType } from '@/types'

export interface TicketPrefill {
  description: string
  labels: string[]
  note: string
  priority: Priority
  /** Where the error came from, as the dialog summary shows it. */
  source: { label: string; url: string }
  team: string
  title: string
  type: TicketType
}

const PRIORITY: Record<string, Priority> = {
  critical: 'urgent',
  high: 'high',
  low: 'low',
}

export function frameText(frame: ErrorFrame): string {
  const at = [frame.file ?? '?', frame.line, frame.column]
    .filter((v) => v != null)
    .join(':')
  return frame.function ? `${at} in ${frame.function}` : at
}

/**
 * The fields of a ticket for an error. Only the title, the message, the
 * counts, the releases and the frame positions are copied. Variables,
 * source lines, user data, breadcrumbs and recordings never are.
 */
export function ticketPrefill({
  detail,
  errorUrl,
  event,
  provider,
  range,
  team,
}: {
  detail: ErrorDetail
  errorUrl: string
  event?: ErrorEvent
  provider: string
  range: string
  team: string
}): TicketPrefill {
  const exception = event?.exceptions[0]
  const frames = exception?.frames.filter((f) => f.in_app) ?? []
  const counts = [
    `${detail.events.toLocaleString('en-US')} events`,
    detail.users != null && `${detail.users.toLocaleString('en-US')} users`,
    detail.sessions != null &&
      `${detail.sessions.toLocaleString('en-US')} sessions`,
  ]
    .filter(Boolean)
    .join(', ')
  const releases = [
    detail.first_release && `First seen in ${detail.first_release}.`,
    detail.latest_release && `Latest release ${detail.latest_release}.`,
    detail.commit && `Commit ${detail.commit}.`,
  ]
    .filter(Boolean)
    .join(' ')
  const fn = frames[0]?.function
  return {
    description: [
      detail.title,
      detail.message && detail.message !== detail.title && detail.message,
      frames.length > 0 && frames.map(frameText).join('\n'),
      `${counts} in ${range}. ${releases}`.trim(),
      `Error: ${errorUrl}`,
      `${provider}: ${detail.url}`,
    ]
      .filter(Boolean)
      .join('\n\n'),
    labels:
      detail.substatus === 'regressed' ? ['error', 'regression'] : ['error'],
    note: 'Variable values, user data and breadcrumbs are not copied. The ticket links to them, and Imbi checks permission there.',
    priority: PRIORITY[detail.severity ?? ''] ?? 'normal',
    source: {
      label: `${provider} ${detail.short_id ?? detail.id}`,
      url: detail.url,
    },
    team,
    title: (fn ? `${detail.title} in ${fn}` : detail.title).slice(0, 200),
    type: 'bug',
  }
}

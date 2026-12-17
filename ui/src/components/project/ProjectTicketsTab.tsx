import { useCallback } from 'react'

import {
  type TicketHref,
  TicketHrefProvider,
} from '@/components/agents/agentsNav'
import { TicketsSplit } from '@/components/agents/TasksPage'

/**
 * Operations › Tickets: the ticket inbox of one project, with the open
 * ticket in the project's address (`<basePath>/<short id>[/<tab>]`).
 * The project's tickets are in its organization, so the address has no
 * org. The caller checks `ticket:read`.
 */
export function ProjectTicketsTab({
  basePath,
  orgSlug,
  projectId,
  shortId,
  tab,
}: {
  basePath: string
  orgSlug: string
  projectId: string
  shortId?: string
  tab?: string
}) {
  const ticketHref = useCallback<TicketHref>(
    (_org, ...ticket) =>
      [basePath, ...ticket.map(encodeURIComponent)].join('/'),
    [basePath],
  )
  return (
    <TicketHrefProvider value={ticketHref}>
      <div className="border-tertiary h-[calc(100vh-16rem)] min-h-128 overflow-hidden rounded-lg border">
        <TicketsSplit
          orgSlug={orgSlug}
          projectId={projectId}
          shortId={shortId}
          tab={tab}
        />
      </div>
    </TicketHrefProvider>
  )
}

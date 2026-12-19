import { Link } from 'react-router-dom'

import { useAgentList } from '@/components/agents/agentQueries'
import { ticketsPath } from '@/components/agents/agentsNav'
import { PriorityBadge } from '@/components/agents/priority'
import { statusKind, statusLabel } from '@/components/agents/taskEvents'
import { OPEN_STATUSES } from '@/components/agents/taskFilters'
import { useTickets } from '@/components/agents/taskQueries'
import { AdminTable } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { StatusBadge } from '@/components/ui/status-badge'
import { UserIdentity } from '@/components/ui/user-identity'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import type { Initiative, TicketListItem } from '@/types'

// ponytail: the first page only; the Tickets page has the full list.
const LIMIT = 100

/** The open tickets of an initiative, and the way to all of them. With
 * `?show=hidden`, the hidden tickets of the PM agent (ADR 0040). */
export function InitiativeTickets({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const [params, patch] = useUrlPatch()
  const hidden = params.get('show') === 'hidden'
  const { data, error, isLoading } = useTickets(orgSlug, {
    initiative: [initiative.key],
    limit: LIMIT,
    ...(hidden ? { hidden } : { status: OPEN_STATUSES }),
  })
  const { data: agents = [] } = useAgentList(orgSlug)
  if (error) return <ErrorBanner error={error} title="Failed to load tickets" />
  const assignee = (t: TicketListItem) =>
    t.assignee ? (
      <UserIdentity email={t.assignee} linkToProfile={false} size="small" />
    ) : t.agent_id ? (
      (agents.find((a) => a.id === t.agent_id)?.name ?? t.agent_id)
    ) : (
      <span className="text-tertiary">Unassigned</span>
    )
  const open = initiative.open_tickets
  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-3">
        <SegmentedControl
          ariaLabel="Tickets"
          onValueChange={(v) => patch({ show: v === 'hidden' ? v : null })}
          value={hidden ? 'hidden' : 'open'}
        >
          <SegmentedControlItem value="open">Open</SegmentedControlItem>
          <SegmentedControlItem value="hidden">Hidden</SegmentedControlItem>
        </SegmentedControl>
        <span className="text-tertiary mr-auto text-sm">
          {hidden
            ? (data?.length ?? 0) >= LIMIT
              ? `Analysis by the PM agent. Showing the newest ${LIMIT}`
              : 'Analysis by the PM agent; they open only from here'
            : open > LIMIT
              ? `The first ${LIMIT} of ${open} open`
              : `${open} open`}
        </span>
        {!hidden && (
          <Button asChild size="sm" variant="outline">
            <Link
              to={`${ticketsPath(orgSlug)}?initiative=${encodeURIComponent(initiative.key)}`}
            >
              Show in Tickets
            </Link>
          </Button>
        )}
      </div>
      <AdminTable
        columns={[
          {
            header: 'Ticket',
            key: 'ticket',
            render: (t) => (
              <div className="min-w-0">
                <div className="text-primary font-medium">{t.title}</div>
                <div className="text-tertiary font-mono text-xs">
                  {t.short_id}
                </div>
              </div>
            ),
          },
          {
            header: 'State',
            key: 'state',
            render: (t) => (
              <StatusBadge status={statusKind(t)}>{statusLabel(t)}</StatusBadge>
            ),
          },
          {
            header: 'Priority',
            key: 'priority',
            render: (t) =>
              t.priority === 'normal' ? (
                <span className="text-tertiary">Normal</span>
              ) : (
                <PriorityBadge priority={t.priority} />
              ),
          },
          { header: 'Assignee', key: 'assignee', render: assignee },
          {
            cellAlign: 'right',
            header: 'Updated',
            key: 'updated',
            render: (t) => (
              <RelativeTime
                className="text-tertiary text-xs"
                value={t.updated_at}
              />
            ),
          },
        ]}
        emptyMessage={hidden ? 'No hidden tickets.' : 'No open tickets.'}
        getRowHref={(t) => ticketsPath(orgSlug, t.short_id)}
        getRowKey={(t) => t.id}
        getRowLabel={(t) => t.title}
        loading={isLoading}
        rows={data ?? []}
      />
    </div>
  )
}

import { useState } from 'react'

import { Link } from 'react-router-dom'

import { CornerDownRight, Plus } from 'lucide-react'

import { useAgentList } from '@/components/agents/agentQueries'
import { ticketsPath } from '@/components/agents/agentsNav'
import { NewTaskDialog } from '@/components/agents/NewTaskDialog'
import { PriorityBadge } from '@/components/agents/priority'
import { statusKind, statusLabel } from '@/components/agents/taskEvents'
import { OPEN_STATUSES } from '@/components/agents/taskFilters'
import { useAllTickets } from '@/components/agents/taskQueries'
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
import { useHasPermission } from '@/hooks/useHasPermission'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import type { Initiative, TicketListItem } from '@/types'

const EMPTY = {
  all: 'No tickets.',
  hidden: 'No hidden tickets.',
  open: 'No open tickets.',
}

/** The tickets of an initiative, each child under its parent. With
 * `?show=open`, only the open ones; with `?show=hidden`, the hidden
 * tickets of the PM agent (ADR 0040). */
export function InitiativeTickets({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const [params, patch] = useUrlPatch()
  const show = params.get('show')
  const view = show === 'open' || show === 'hidden' ? show : 'all'
  const hidden = view === 'hidden'
  const [creating, setCreating] = useState(false)
  // No ticket can join an initiative that is done or cancelled.
  const canCreate =
    useHasPermission('ticket:create', orgSlug) && initiative.status === 'active'
  const { data, error, isLoading } = useAllTickets(orgSlug, {
    initiative: [initiative.key],
    // The counts of the initiative include these.
    swarm_runs: true,
    ...(hidden && { hidden }),
    ...(view === 'open' && { status: OPEN_STATUSES }),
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
  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-3">
        <SegmentedControl
          ariaLabel="Tickets"
          onValueChange={(v) => patch({ show: v === 'all' ? null : v })}
          value={view}
        >
          <SegmentedControlItem value="all">All</SegmentedControlItem>
          <SegmentedControlItem value="open">Open</SegmentedControlItem>
          <SegmentedControlItem value="hidden">Hidden</SegmentedControlItem>
        </SegmentedControl>
        <span className="text-tertiary mr-auto text-sm">
          {hidden
            ? 'Analysis by the PM agent; they open only from here'
            : `${initiative.tickets} tickets, ${initiative.open_tickets} open`}
        </span>
        {!hidden && (
          <Button asChild size="sm" variant="outline">
            <Link
              to={`${ticketsPath(orgSlug)}?initiative=${encodeURIComponent(initiative.key)}&swarm_runs=1`}
            >
              Show in Tickets
            </Link>
          </Button>
        )}
        {!hidden && canCreate && (
          <Button onClick={() => setCreating(true)} size="sm">
            <Plus className="mr-2 size-4" />
            New ticket
          </Button>
        )}
      </div>
      <AdminTable
        columns={[
          {
            header: 'Ticket',
            key: 'ticket',
            render: ({ depth, ...t }) => (
              <div
                className="flex min-w-0 gap-2"
                style={{ paddingLeft: `${Math.max(depth - 1, 0) * 1.5}rem` }}
              >
                {depth > 0 && (
                  <CornerDownRight
                    aria-hidden
                    className="text-tertiary mt-0.5 size-4 shrink-0"
                  />
                )}
                <div className="min-w-0">
                  <div className="text-primary font-medium">{t.title}</div>
                  <div className="text-tertiary font-mono text-xs">
                    {t.short_id}
                    {t.parent_short_id && (
                      <span className="font-sans">
                        {' · '}child of {t.parent_short_id}
                      </span>
                    )}
                  </div>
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
        emptyMessage={EMPTY[view]}
        getRowHref={(t) => ticketsPath(orgSlug, t.short_id)}
        getRowKey={(t) => t.id}
        getRowLabel={(t) => t.title}
        loading={isLoading}
        rows={asTree(data ?? [])}
      />
      <NewTaskDialog
        initiativeKey={initiative.key}
        isOpen={creating}
        onClose={() => setCreating(false)}
      />
    </div>
  )
}

/** Each ticket that has its parent in the list goes under that parent,
 * oldest child first. The others keep the order of the list. */
function asTree(tickets: TicketListItem[]) {
  const listed = new Set(tickets.map((t) => t.short_id))
  const children = new Map<null | string, TicketListItem[]>()
  for (const t of tickets) {
    const key =
      t.parent_short_id && listed.has(t.parent_short_id)
        ? t.parent_short_id
        : null
    const siblings = children.get(key)
    if (siblings) siblings.push(t)
    else children.set(key, [t])
  }
  const rows: (TicketListItem & { depth: number })[] = []
  const add = (t: TicketListItem, depth: number) => {
    rows.push({ ...t, depth })
    for (const child of [...(children.get(t.short_id) ?? [])].reverse())
      add(child, depth + 1)
  }
  for (const root of children.get(null) ?? []) add(root, 0)
  return rows
}

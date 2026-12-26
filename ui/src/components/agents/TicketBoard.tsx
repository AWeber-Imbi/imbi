import { useState } from 'react'

import { Link } from 'react-router-dom'

import {
  type CollisionDetection,
  DndContext,
  type DragEndEvent,
  DragOverlay,
  type KeyboardCoordinateGetter,
  KeyboardSensor,
  PointerSensor,
  pointerWithin,
  rectIntersection,
  useDraggable,
  useDroppable,
  useSensor,
  useSensors,
} from '@dnd-kit/core'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { GripVertical } from 'lucide-react'

import { listAllTickets, updateTicket } from '@/api/endpoints'
import {
  labelOf,
  processOf,
  useInitiative,
} from '@/components/initiatives/initiativeData'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Sk } from '@/components/ui/skeleton'
import { StatusBadge } from '@/components/ui/status-badge'
import { useHasPermission } from '@/hooks/useHasPermission'
import { queryKeys } from '@/lib/queryKeys'
import { cn } from '@/lib/utils'
import type { TicketListItem } from '@/types'

import { useAgentList } from './agentQueries'
import { ticketsPath } from './agentsNav'
import { PriorityBadge } from './priority'
import { assigneeOf, statusKind, statusLabel } from './taskEvents'
import { AgentMark, PersonMark } from './TaskFilterBar'
import { OPEN_STATUSES } from './taskFilters'
import {
  errorMessage,
  LIST_POLL_MS,
  refreshTicket,
  useTicketFilterSchema,
} from './taskQueries'

/** The column of the tickets that have no stage. */
const NONE = ''

const columnLabel = (stage: string) => (stage ? labelOf(stage) : 'No stage')

const stageOf = (ticket: TicketListItem) =>
  String(ticket.custom_fields.stage ?? NONE)

/** The column under the pointer. A keyboard move has no pointer. */
const overColumn: CollisionDetection = (args) =>
  args.pointerCoordinates ? pointerWithin(args) : rectIntersection(args)

/** An arrow key moves the card to the column on that side. */
const columnCoordinates: KeyboardCoordinateGetter = (event, { context }) => {
  const step = { ArrowLeft: -1, ArrowRight: 1 }[event.code]
  if (!step) return undefined
  event.preventDefault()
  const columns = context.droppableContainers
    .getEnabled()
    .flatMap(({ id }) => {
      const rect = context.droppableRects.get(id)
      return rect ? [{ id, rect }] : []
    })
    .sort((a, b) => a.rect.left - b.rect.left)
  const from = columns.findIndex((c) => c.id === context.over?.id)
  const to = columns[from + step]?.rect
  return to && { x: to.left, y: to.top }
}

interface CardProps {
  agent?: { icon?: null | string; id?: null | string; name: string }
  orgSlug: string
  refused?: string
  ticket: TicketListItem
}

/**
 * The open tickets of an initiative or of a team, with one column for
 * each value of the custom field `stage`, or each stage of the process. A
 * move to a column sets the stage. A card that Imbi refuses goes back and
 * shows the reason.
 */
export function TicketBoard({
  filter,
  orgSlug,
}: {
  filter: { initiative: string[] } | { team: string[] }
  orgSlug: string
}) {
  const queryClient = useQueryClient()
  const canMove = useHasPermission('ticket:manage', orgSlug)
  const { data: agents = [] } = useAgentList(orgSlug)
  // The page of the initiative has it already. No key: no request.
  const { data: initiative } = useInitiative(
    orgSlug,
    'initiative' in filter ? filter.initiative[0] : '',
  )
  const schema = useTicketFilterSchema(orgSlug)
  const params = {
    ...filter,
    limit: 100,
    status: OPEN_STATUSES,
    // The open count of an initiative includes these.
    ...('initiative' in filter && { swarm_runs: true }),
  }
  const queryKey = queryKeys.tickets(orgSlug, { all: true, ...params })
  const tickets = useQuery({
    queryFn: ({ signal }) => listAllTickets(orgSlug, params, signal),
    queryKey,
    refetchInterval: LIST_POLL_MS,
  })
  // The stage that each card moves to, until Imbi answers.
  const [moves, setMoves] = useState<Record<string, string>>({})
  const [refused, setRefused] = useState<Record<string, string>>({})
  const [dragged, setDragged] = useState<string>()
  const move = useMutation({
    mutationFn: ({ stage, ticket }: { stage: string; ticket: string }) =>
      updateTicket(orgSlug, ticket, {
        custom_fields: { stage: stage || null },
      }),
    onError: (error, { ticket }) =>
      setRefused((r) => ({ ...r, [ticket]: errorMessage(error) })),
    onMutate: ({ stage, ticket }) => {
      setRefused(({ [ticket]: _, ...rest }) => rest)
      setMoves((m) => ({ ...m, [ticket]: stage }))
    },
    onSettled: (_data, _error, { ticket }) => {
      setMoves(({ [ticket]: _, ...rest }) => rest)
      // Not awaited: a team can have many pages of tickets.
      void refreshTicket(queryClient, orgSlug, ticket)
    },
    onSuccess: ({ custom_fields }, { ticket }) =>
      queryClient.setQueryData<TicketListItem[]>(queryKey, (list) =>
        list?.map((t) => (t.short_id === ticket ? { ...t, custom_fields } : t)),
      ),
  })
  const sensors = useSensors(
    // A short distance, so that a click still opens the ticket.
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    useSensor(KeyboardSensor, { coordinateGetter: columnCoordinates }),
  )
  if (!schema.data || !tickets.data) {
    const error = schema.error ?? tickets.error
    return error ? (
      <ErrorBanner error={error} title="Failed to load board" />
    ) : (
      <div aria-busy>
        <Sk h={320} />
      </div>
    )
  }

  // The stages of the process of the initiative, else of the blueprint.
  const table = processOf(initiative)
  const declared = table.length
    ? table.map((s) => s.stage)
    : [
        NONE,
        ...(schema.data.filterable.find((f) => f.field === 'stage')?.enum ??
          []),
      ]
  const at = (t: TicketListItem) => moves[t.short_id] ?? stageOf(t)
  const columns = [
    ...new Set([
      ...declared,
      ...tickets.data.map(stageOf),
      ...Object.values(moves),
    ]),
  ]
  if (columns.length < 2 && !table.length)
    return (
      <p className="text-secondary text-sm">
        The board has one column for each stage. To use it, add a blueprint of
        type Ticket with a property <code>stage</code> that has a list of
        values.
      </p>
    )
  // The tickets that a person ranked, by rank, then the others, as the
  // list has them: newest first.
  const rank = (t: TicketListItem) => t.backlog_rank ?? Infinity
  const ordered = [...tickets.data].sort((a, b) =>
    rank(a) === rank(b) ? 0 : rank(a) - rank(b),
  )
  const find = (id?: number | string) =>
    tickets.data.find((t) => t.short_id === id)
  const nameOf = (id: number | string) => find(id)?.title ?? String(id)
  const card = (t: TicketListItem) => ({
    agent: agents.find((a) => a.id === t.agent_id),
    orgSlug,
    refused: refused[t.short_id],
    ticket: t,
  })
  const held = find(dragged)
  const onDragEnd = ({ active, over }: DragEndEvent) => {
    setDragged(undefined)
    const ticket = find(active.id)
    if (over && ticket && over.id !== at(ticket))
      move.mutate({ stage: String(over.id), ticket: ticket.short_id })
  }
  return (
    <DndContext
      accessibility={{
        announcements: {
          onDragCancel: ({ active }) => `${nameOf(active.id)} did not move.`,
          onDragEnd: ({ active, over }) =>
            over
              ? `${nameOf(active.id)} is in ${columnLabel(String(over.id))}.`
              : `${nameOf(active.id)} did not move.`,
          onDragOver: ({ over }) =>
            over ? `Over ${columnLabel(String(over.id))}.` : undefined,
          onDragStart: ({ active }) => `Holds ${nameOf(active.id)}.`,
        },
        screenReaderInstructions: {
          draggable:
            'Press Space to hold the ticket. Press the left or the right arrow to choose a stage. Press Space to set it, or Escape to cancel.',
        },
      }}
      collisionDetection={overColumn}
      onDragCancel={() => setDragged(undefined)}
      onDragEnd={onDragEnd}
      onDragStart={({ active }) => setDragged(String(active.id))}
      sensors={sensors}
    >
      <div className="flex items-stretch gap-3 overflow-x-auto pb-2">
        {columns.map((stage) => {
          const cards = ordered.filter((t) => at(t) === stage)
          return (
            <Column count={cards.length} key={stage} stage={stage}>
              {cards.map((t) => (
                <TicketCard
                  canMove={canMove && !(t.short_id in moves)}
                  key={t.short_id}
                  {...card(t)}
                />
              ))}
            </Column>
          )
        })}
      </div>
      <DragOverlay dropAnimation={null}>
        {held && <CardBody {...card(held)} className="shadow-lg" />}
      </DragOverlay>
    </DndContext>
  )
}

function CardBody({
  agent,
  className,
  grip,
  orgSlug,
  refused,
  ticket,
}: CardProps & { className?: string; grip?: React.ReactNode }) {
  return (
    <div
      className={cn(
        'flex flex-col gap-2 rounded-md border border-tertiary bg-primary p-3',
        className,
      )}
    >
      <div className="flex items-start gap-2">
        <Link
          className="text-primary min-w-0 flex-1 text-sm font-medium wrap-break-word hover:underline"
          draggable={false}
          to={ticketsPath(orgSlug, ticket.short_id)}
        >
          {ticket.title}
        </Link>
        {grip}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {ticket.assignee ? (
          <PersonMark email={ticket.assignee} />
        ) : (
          agent?.id && <AgentMark agent={{ ...agent, id: agent.id }} />
        )}
        <span className="sr-only">
          {assigneeOf(ticket, (id) => agent?.name ?? id)}
        </span>
        <span className="text-tertiary font-mono text-xs">
          {ticket.short_id}
        </span>
        <PriorityBadge priority={ticket.priority} />
        <StatusBadge status={statusKind(ticket)}>
          {statusLabel(ticket)}
        </StatusBadge>
      </div>
      {refused && (
        <p className="text-danger text-xs" role="alert">
          The ticket did not move. {refused}
        </p>
      )}
    </div>
  )
}

function Column({
  children,
  count,
  stage,
}: {
  children: React.ReactNode
  count: number
  stage: string
}) {
  const { isOver, setNodeRef } = useDroppable({ id: stage })
  return (
    <section
      aria-label={columnLabel(stage)}
      className={cn(
        'flex min-h-40 w-72 shrink-0 flex-col gap-2 rounded-lg border bg-secondary p-2',
        isOver ? 'border-amber-border' : 'border-transparent',
      )}
      ref={setNodeRef}
    >
      <h2 className="text-primary px-1 text-sm font-medium">
        {columnLabel(stage)}
        <span className="text-tertiary ml-2 font-normal">{count}</span>
      </h2>
      {children}
    </section>
  )
}

/** A card: the pointer drags all of it, the keyboard its handle. */
function TicketCard({ canMove, ...card }: CardProps & { canMove: boolean }) {
  const { attributes, isDragging, listeners, setActivatorNodeRef, setNodeRef } =
    useDraggable({ disabled: !canMove, id: card.ticket.short_id })
  return (
    <div
      className={cn(canMove && 'cursor-grab', isDragging && 'opacity-40')}
      onPointerDown={listeners?.onPointerDown as React.PointerEventHandler}
      ref={setNodeRef}
    >
      <CardBody
        {...card}
        grip={
          canMove && (
            <button
              {...attributes}
              aria-label={`Move ${card.ticket.title}`}
              className="text-tertiary hover:text-primary shrink-0 cursor-grab"
              onKeyDown={listeners?.onKeyDown as React.KeyboardEventHandler}
              ref={setActivatorNodeRef}
              type="button"
            >
              <GripVertical className="size-4" />
            </button>
          )
        }
      />
    </div>
  )
}

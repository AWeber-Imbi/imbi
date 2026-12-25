import { type ReactNode, useState } from 'react'

import { Link } from 'react-router-dom'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Check } from 'lucide-react'
import { toast } from 'sonner'

import {
  controlTicket,
  getTicket,
  handOffTicket,
  listReviewerCandidates,
  nudgeTicket,
  rankTicket,
  requestPullRequestReviewers,
  setTicketStatus,
  unrankTicket,
  updateTicket,
} from '@/api/endpoints'
import { ticketsPath } from '@/components/agents/agentsNav'
import { HandOffControl } from '@/components/agents/HandOffControl'
import { requestsFrom } from '@/components/agents/taskEvents'
import {
  errorMessage,
  useTicket,
  useTicketEvents,
  useTicketMutation,
} from '@/components/agents/taskQueries'
import { RequestCard } from '@/components/agents/TaskTabs'
import { usePeople } from '@/components/agents/ticketAttributes'
import { GateActions } from '@/components/initiatives/GateActions'
import { Button } from '@/components/ui/button'
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command'
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover'
import { MaybeTooltip } from '@/components/ui/tooltip'
import { useAuth } from '@/hooks/useAuth'
import { queryKeys } from '@/lib/queryKeys'
import { cn } from '@/lib/utils'
import type { Ticket, TicketTodoItem, WorkNext } from '@/types'

import {
  type HandedOffGroup,
  nudgeMessage,
  promoteLabel,
  promoteStep,
} from './todoMath'

type Variant = 'default' | 'ghost' | 'outline'

/** The actions of a Handed off row. */
export function HandedOffActions({
  group,
  me,
  orgSlug,
  t,
}: {
  group: HandedOffGroup
  me: string
  orgSlug: string
  t: { assignee_kind: string; short_id: string }
}) {
  const id = t.short_id
  if (t.assignee_kind === 'agent')
    return (
      <div className="flex justify-end gap-1.5">
        <LinkAction to={ticketsPath(orgSlug, id)}>Watch</LinkAction>
        <MutationAction
          label="Cancel"
          orgSlug={orgSlug}
          run={() => controlTicket(orgSlug, id, 'cancel')}
          shortId={id}
          variant="ghost"
        />
      </div>
    )
  return (
    <div className="flex justify-end gap-1.5">
      {group === 'Waiting' && <NudgeAction orgSlug={orgSlug} shortId={id} />}
      <MutationAction
        label="Take back"
        orgSlug={orgSlug}
        run={() =>
          handOffTicket(orgSlug, id, { assignee: me, assignee_kind: 'person' })
        }
        shortId={id}
        variant="ghost"
      />
    </div>
  )
}

/**
 * The buttons of a To do row, by its action. Request reviewer waits for its
 * API (the GitHub permission check).
 */
export function TodoActions({
  layout = 'row',
  onRank,
  orgSlug,
  t,
}: {
  /** `card`: from the left, with Request reviewer as a ghost button. */
  layout?: 'card' | 'row'
  onRank: () => void
  orgSlug: string
  t: TicketTodoItem
}) {
  const id = t.short_id
  const view = ticketsPath(orgSlug, id)
  const isPerson = t.assignee_kind === 'person'
  const pr = t.pull_requests.find((p) => p.unshipped) ?? t.pull_requests[0]
  const step = promoteStep(t)
  const project = t.projects.length === 1 ? t.projects[0] : null
  const close = (outcome: 'cancelled_by_human' | 'done_acted') => () =>
    setTicketStatus(orgSlug, id, { outcome, status: 'closed' })
  const actions: ReactNode[] = []
  switch (t.stage) {
    case 'answer':
      if (t.request_id)
        actions.push(
          <ReplyAction
            key="reply"
            orgSlug={orgSlug}
            requestId={t.request_id}
            shortId={id}
          />,
        )
      actions.push(
        <LinkAction key="view" to={view} variant="ghost">
          View session
        </LinkAction>,
      )
      break
    case 'go_no_go':
      actions.push(
        <MaybeTooltip
          key="rank"
          label="Pick where it goes in your backlog of ranked tickets"
        >
          <Button onClick={onRank} size="sm">
            Rank
          </Button>
        </MaybeTooltip>,
        isPerson && t.status === 'open' ? (
          <MutationAction
            key="start"
            label="Start"
            onSuccess={() => toast(`${id} is in progress`)}
            orgSlug={orgSlug}
            run={() => setTicketStatus(orgSlug, id, { status: 'in_progress' })}
            shortId={id}
            tooltip="Mark it in progress: you are working on it now"
          />
        ) : (
          // An agent ticket starts when a runner claims it: rank it first.
          <StartAgentAction key="start" orgSlug={orgSlug} shortId={id} />
        ),
        <HandOffControl
          key={`handoff:${orgSlug}:${id}`}
          label="Hand off"
          orgSlug={orgSlug}
          task={asTicket(t)}
          tooltip="Give it to a person or an agent to work on"
        />,
        <MutationAction
          key="park"
          label="Park"
          orgSlug={orgSlug}
          run={() => park(orgSlug, id)}
          shortId={id}
          tooltip="Set it aside: it leaves Go / no-go until the parked label is removed"
        />,
        <MutationAction
          key="close"
          label="Close"
          orgSlug={orgSlug}
          run={
            isPerson
              ? close('cancelled_by_human')
              : () => controlTicket(orgSlug, id, 'cancel')
          }
          shortId={id}
          tooltip="Close it as cancelled, without doing the work"
          variant="ghost"
        />,
      )
      break
    case 'held':
      actions.push(
        <LinkAction key="view" to={view}>
          View
        </LinkAction>,
      )
      break
    case 'merge':
    case 'verify':
      // A person handoff came back: check it, then close it or send it
      // back.
      if (t.stage === 'merge' && pr)
        actions.push(
          <LinkAction external key="pr" to={pr.url} variant="default">
            View PR ↗
          </LinkAction>,
        )
      actions.push(
        <LinkAction key="view" to={view}>
          View
        </LinkAction>,
        <MutationAction
          key="accept"
          label="Accept and close"
          orgSlug={orgSlug}
          run={close('done_acted')}
          shortId={id}
        />,
        <HandOffControl
          key={`back:${orgSlug}:${id}`}
          label="Send back"
          orgSlug={orgSlug}
          task={asTicket(t)}
        />,
      )
      break
    case 'review':
      actions.push(
        <LinkAction
          key="view"
          to={view}
          variant={t.process_stage ? 'outline' : 'default'}
        >
          Review result
        </LinkAction>,
        <GateActions
          assignee={t.assignee}
          initiative={t.initiative}
          key="gate"
          orgSlug={orgSlug}
          shortId={id}
          skipped={t.skipped_gates}
          stage={t.process_stage}
        >
          <MutationAction
            label="Accept and close"
            orgSlug={orgSlug}
            run={close('done_acted')}
            shortId={id}
          />
          <HandOffControl
            key={`back:${orgSlug}:${id}`}
            label="Send back"
            orgSlug={orgSlug}
            task={asTicket(t)}
          />
        </GateActions>,
      )
      break
    case 'ship': {
      const shipProject = pr?.project_id ?? project?.id
      if (step?.tag && shipProject)
        actions.push(
          <LinkAction
            key="promote"
            to={`/projects/${encodeURIComponent(shipProject)}/deployments`}
            variant="default"
          >
            {promoteLabel(step)}
          </LinkAction>,
        )
      else if (step)
        actions.push(
          <span className="text-tertiary text-xs" key="promote">
            {promoteLabel(step)}
          </span>,
        )
      if (pr)
        actions.push(
          <LinkAction external key="pr" to={pr.url}>
            View PR ↗
          </LinkAction>,
        )
      break
    }
  }
  const openPr = t.pull_requests.find((p) => p.state === 'open' && p.number)
  const reviewProject = openPr?.project_id ?? project?.id
  if (
    (t.stage === 'review' || t.stage === 'ship') &&
    openPr?.number &&
    reviewProject
  )
    actions.push(
      <ReviewerAction
        key={`reviewer:${orgSlug}:${id}:${reviewProject}:${openPr.number}`}
        number={openPr.number}
        orgSlug={orgSlug}
        projectId={reviewProject}
        ticketId={id}
        variant={layout === 'card' ? 'ghost' : 'outline'}
      />,
    )
  return (
    <div
      className={cn(
        'flex flex-wrap items-center',
        layout === 'card' ? 'gap-2' : 'justify-end gap-1.5',
      )}
    >
      {actions}
    </div>
  )
}

/** Take the Work next ticket when no one has it, and start it. */
export function WorkNextAction({
  orgSlug,
  t,
}: {
  orgSlug: string
  t: NonNullable<WorkNext['ticket']>
}) {
  const id = t.short_id
  // The API matches the email with its case.
  const email = useAuth().user?.email
  if (!t.assignee && !email) return null
  return (
    <MutationAction
      label={t.assignee ? 'Start' : 'Take and start'}
      onSuccess={() => toast(`${id} is in progress`)}
      orgSlug={orgSlug}
      run={async () => {
        if (!t.assignee)
          await handOffTicket(orgSlug, id, {
            assignee: email,
            assignee_kind: 'person',
            only_unassigned: true,
          })
        return setTicketStatus(orgSlug, id, { status: 'in_progress' })
      }}
      shortId={id}
    />
  )
}

/** The fields of a To do row that the hand-off control reads. */
function asTicket(t: TicketTodoItem) {
  return {
    assignee: t.assignee ?? null,
    assignee_kind: t.assignee_kind as Ticket['assignee_kind'],
    owner: t.owner,
    short_id: t.short_id,
    status: t.status as Ticket['status'],
  }
}

/** A link styled as a small button. */
function LinkAction({
  children,
  external,
  to,
  variant = 'outline',
}: {
  children: ReactNode
  external?: boolean
  to: string
  variant?: Variant
}) {
  return (
    <Button asChild size="sm" variant={variant}>
      {external ? (
        <a href={to} rel="noreferrer" target="_blank">
          {children}
        </a>
      ) : (
        <Link to={to}>{children}</Link>
      )}
    </Button>
  )
}

/** A button that runs one ticket mutation and shows its error. */
function MutationAction({
  label,
  onSuccess,
  orgSlug,
  run,
  shortId,
  tooltip,
  variant = 'outline',
}: {
  label: string
  /** Runs after the mutation succeeds, even if the row unmounts. */
  onSuccess?: () => void
  orgSlug: string
  run: () => Promise<unknown>
  shortId: string
  /** What the button does, shown on hover. */
  tooltip?: string
  variant?: Variant
}) {
  // Not mutate()'s onSuccess: that is dropped when the refetch after a
  // success moves the row away and unmounts this button.
  const m = useTicketMutation(orgSlug, shortId, async () => {
    const result = await run()
    onSuccess?.()
    return result
  })
  return (
    <>
      <MaybeTooltip label={tooltip}>
        <Button
          disabled={m.isPending}
          onClick={() => m.mutate(undefined)}
          size="sm"
          variant={variant}
        >
          {label}
        </Button>
      </MaybeTooltip>
      {m.error && (
        <span className="text-danger text-xs" role="alert">
          {errorMessage(m.error)}
        </span>
      )}
    </>
  )
}

/** Nudge: a Slack message to the person who has the ticket. */
function NudgeAction({
  orgSlug,
  shortId,
}: {
  orgSlug: string
  shortId: string
}) {
  const m = useTicketMutation(orgSlug, shortId, () =>
    nudgeTicket(orgSlug, shortId),
  )
  return (
    <>
      {m.isSuccess && <span className="text-tertiary text-xs">Nudged</span>}
      {m.error && (
        <span className="text-tertiary text-xs" role="status">
          {nudgeMessage(m.error)}
        </span>
      )}
      <Button
        disabled={m.isPending || m.isSuccess}
        onClick={() => m.mutate(undefined)}
        size="sm"
        variant="outline"
      >
        Nudge
      </Button>
    </>
  )
}

/** Park: add the `parked` label; a parked ticket leaves Go / no-go. */
async function park(orgSlug: string, shortId: string) {
  const ticket = await getTicket(orgSlug, shortId)
  if (ticket.labels.includes('parked')) return ticket
  return updateTicket(orgSlug, shortId, {
    labels: [...ticket.labels, 'parked'],
  })
}

/** Reply: the request card of the ticket page, in a popover. */
function ReplyAction({
  orgSlug,
  requestId,
  shortId,
}: {
  orgSlug: string
  requestId: string
  shortId: string
}) {
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button size="sm">Reply</Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-130 p-0">
        <RequestLoader
          orgSlug={orgSlug}
          requestId={requestId}
          shortId={shortId}
        />
      </PopoverContent>
    </Popover>
  )
}

/** The open request of a ticket, read when the popover opens. */
function RequestLoader({
  orgSlug,
  requestId,
  shortId,
}: {
  orgSlug: string
  requestId: string
  shortId: string
}) {
  const task = useTicket(orgSlug, shortId)
  const events = useTicketEvents(orgSlug, shortId, false)
  const error = task.error ?? events.error
  if (error)
    return (
      <p className="text-danger text-sm" role="alert">
        {errorMessage(error)}
      </p>
    )
  if (!task.data || !events.data)
    return <p className="text-tertiary text-sm">Loading…</p>
  const request = requestsFrom(events.data, Date.now()).find(
    (r) => r.id === requestId,
  )
  if (!request)
    return <p className="text-tertiary text-sm">Request not found.</p>
  return <RequestCard orgSlug={orgSlug} request={request} task={task.data} />
}

/**
 * Ask people to review the open pull request of a row. Only people with a
 * connected GitHub identity can be chosen.
 */
function ReviewerAction({
  number,
  orgSlug,
  projectId,
  ticketId,
  variant,
}: {
  number: number
  orgSlug: string
  projectId: string
  ticketId: string
  variant: Variant
}) {
  const [open, setOpen] = useState(false)
  const [logins, setLogins] = useState<string[]>([])
  const toggle = (login: string) =>
    setLogins((now) =>
      now.includes(login) ? now.filter((l) => l !== login) : [...now, login],
    )
  const request = useMutation({
    mutationFn: () =>
      requestPullRequestReviewers(orgSlug, projectId, number, logins),
    // useMutation-level callbacks still run after the form unmounts.
    onError: (e) =>
      toast.error(
        `Review request on ${ticketId} #${number} failed: ${errorMessage(e)}`,
      ),
    onSuccess: () => {
      setOpen(false)
      setLogins([])
      toast(`Review requested on ${ticketId} #${number}`)
    },
  })
  return (
    <Popover onOpenChange={setOpen} open={open}>
      <PopoverTrigger asChild>
        <Button size="sm" variant={variant}>
          Request reviewer
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-80">
        <form
          className="flex flex-col gap-2"
          onSubmit={(e) => {
            e.preventDefault()
            request.mutate()
          }}
        >
          <ReviewerList logins={logins} onToggle={toggle} orgSlug={orgSlug} />
          {request.error && (
            <span className="text-danger text-xs" role="alert">
              {errorMessage(request.error)}
            </span>
          )}
          <Button
            disabled={
              request.isPending || logins.length === 0 || logins.length > 15
            }
            size="sm"
            type="submit"
          >
            Request review
          </Button>
        </form>
      </PopoverContent>
    </Popover>
  )
}

/** Mounted only in the open popover, so a closed row loads nothing. */
function ReviewerList({
  logins,
  onToggle,
  orgSlug,
}: {
  logins: string[]
  onToggle: (login: string) => void
  orgSlug: string
}) {
  const { isError, isLoading, people } = usePeople(orgSlug)
  const candidates = useQuery({
    queryFn: ({ signal }) => listReviewerCandidates(orgSlug, signal),
    queryKey: queryKeys.reviewerCandidates(orgSlug),
  })
  return (
    <Command label="Search reviewers">
      <CommandInput autoFocus placeholder="Search people" />
      <CommandList>
        <CommandEmpty>
          {isError || candidates.isError
            ? 'Could not load people.'
            : isLoading || candidates.isLoading
              ? 'Loading people…'
              : 'No people with a GitHub identity match.'}
        </CommandEmpty>
        <CommandGroup>
          {people.map((p) => {
            const login = candidates.data?.[p.email]
            if (!login) return null
            const picked = logins.includes(login)
            return (
              <CommandItem
                aria-checked={picked}
                key={p.email}
                onSelect={() => onToggle(login)}
                value={`${p.display_name ?? ''} ${p.email} ${login}`}
              >
                <Check aria-hidden className={cn(!picked && 'invisible')} />
                <span className="truncate">{p.display_name || p.email}</span>
              </CommandItem>
            )
          })}
        </CommandGroup>
      </CommandList>
    </Command>
  )
}

/**
 * Start an agent ticket: rank it first in the backlog, which takes it
 * off Go / no-go. Its agent claims queued tickets by priority, then
 * age; the rank does not change that order, so do not promise pickup.
 * The row leaves To do for Handed off, so say so, and offer Undo for a
 * click made to see what Start does.
 */
function StartAgentAction({
  orgSlug,
  shortId,
}: {
  orgSlug: string
  shortId: string
}) {
  const queryClient = useQueryClient()
  return (
    <MutationAction
      label="Start"
      onSuccess={() =>
        toast(`${shortId} ranked first in your backlog`, {
          action: {
            label: 'Undo',
            onClick: () =>
              void unrankTicket(orgSlug, shortId)
                // The keys useTicketMutation refreshes, so an open
                // detail view drops its Ranked state too.
                .then(() =>
                  Promise.all(
                    [
                      queryKeys.ticket(orgSlug, shortId),
                      queryKeys.ticketEvents(orgSlug, shortId),
                      queryKeys.tickets(orgSlug),
                      queryKeys.ticketsWaiting(orgSlug),
                    ].map((queryKey) =>
                      queryClient.invalidateQueries({ queryKey }),
                    ),
                  ),
                )
                .catch((e: unknown) => toast.error(errorMessage(e as Error))),
          },
          description:
            'Its agent takes it in backlog order. Follow it under Handed off.',
        })
      }
      orgSlug={orgSlug}
      run={() => rankTicket(orgSlug, shortId, null)}
      shortId={shortId}
      tooltip="Say go: rank it first in your backlog for its agent to work"
    />
  )
}

import { useState } from 'react'

import { ArrowRightLeft } from 'lucide-react'

import { handOffTicket } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Textarea } from '@/components/ui/textarea'
import { IconTooltip } from '@/components/ui/tooltip'
import { useAuth } from '@/hooks/useAuth'
import type { Ticket, TicketHandOff } from '@/types'

import { useAgentList } from './agentQueries'
import { isUnassigned } from './taskEvents'
import {
  errorMessage,
  useCanChangeTicket,
  useTicketMutation,
} from './taskQueries'
import { PersonPicker, usePeople } from './ticketAttributes'

/**
 * Hand a ticket to a person or an agent (ADR 0028). An agent ticket
 * goes to a person only. The owner, the assignee, and holders of
 * `ticket:manage` see it. Imbi refuses a ticket with an open session:
 * pause it first. A person ticket can also go to nobody (unassigned).
 */
export function HandOffControl({
  label,
  orgSlug,
  task,
  tooltip = 'Hand off',
}: {
  /** A text button with this label; default: an icon button. */
  label?: string
  orgSlug: string
  task: Pick<
    Ticket,
    'assignee' | 'assignee_kind' | 'owner' | 'short_id' | 'status'
  >
  /** What the button does, shown on hover. */
  tooltip?: string
}) {
  const allowed = useCanChangeTicket(orgSlug, task)
  const { user } = useAuth()
  // The server returns the ticket to its owner, not to the caller.
  const returnLabel =
    user?.email && user.email.toLowerCase() === task.owner?.toLowerCase()
      ? 'Comes back to you to'
      : 'Comes back to the owner to'
  const [open, setOpen] = useState(false)
  const [kind, setKind] = useState<'agent' | 'person'>('person')
  const [assignee, setAssignee] = useState('')
  const [agentSlug, setAgentSlug] = useState('')
  const [note, setNote] = useState('')
  const [returnStep, setReturnStep] = useState<'' | 'merge' | 'verify'>('')
  const {
    isError: peopleError,
    isLoading: peopleLoading,
    people,
  } = usePeople(orgSlug)
  const isPerson = task.assignee_kind === 'person'
  const { data: agentList = [] } = useAgentList(
    open && isPerson ? orgSlug : undefined,
  )
  const handOff = useTicketMutation(
    orgSlug,
    task.short_id,
    (body: TicketHandOff) => handOffTicket(orgSlug, task.short_id, body),
  )
  if (task.status === 'closed' || !allowed) return null

  const toAgent = isPerson && kind === 'agent'
  const agents = agentList.filter((a) => a.enabled)
  /** `person` null unassigns the ticket. */
  const send = (person: null | string) =>
    handOff.mutate(
      {
        ...(toAgent
          ? { agent_slug: agentSlug, assignee_kind: 'agent' }
          : {
              assignee: person,
              assignee_kind: 'person',
              // Only a ticket that goes to a person can come back.
              return_step: person ? returnStep || null : null,
            }),
        note: note.trim() || null,
      },
      {
        onSuccess: () => {
          setOpen(false)
          setAssignee('')
          setNote('')
          setReturnStep('')
        },
      },
    )
  return (
    <Popover
      onOpenChange={(next) => {
        setOpen(next)
        if (next) handOff.reset()
      }}
      open={open}
    >
      <IconTooltip label={tooltip}>
        <PopoverTrigger asChild>
          <Button
            aria-label={label ? undefined : 'Hand off ticket'}
            size="sm"
            variant="outline"
          >
            {label ?? <ArrowRightLeft className="size-4" />}
          </Button>
        </PopoverTrigger>
      </IconTooltip>
      <PopoverContent align="end" className="flex w-80 flex-col gap-3">
        <form
          className="flex flex-col gap-2"
          onSubmit={(e) => {
            e.preventDefault()
            send(assignee)
          }}
        >
          {isPerson && (
            <SegmentedControl
              ariaLabel="Hand off to"
              onValueChange={(v) => setKind(v as 'agent' | 'person')}
              value={kind}
            >
              <SegmentedControlItem value="person">Person</SegmentedControlItem>
              <SegmentedControlItem value="agent">Agent</SegmentedControlItem>
            </SegmentedControl>
          )}
          {toAgent ? (
            <select
              aria-label="Agent"
              className="border-secondary bg-primary h-8 rounded-md border px-2 text-sm"
              onChange={(e) => setAgentSlug(e.target.value)}
              value={agentSlug}
            >
              <option value="">Select an agent</option>
              {agents.map((a) => (
                <option key={a.slug} value={a.slug}>
                  {a.name}
                </option>
              ))}
            </select>
          ) : (
            <PersonPicker
              ariaLabel="Assignee"
              loadError={peopleError}
              loading={peopleLoading}
              onChange={setAssignee}
              people={people}
              value={assignee}
            />
          )}
          {/* An agent that owns the ticket cannot get it back. */}
          {!toAgent && task.owner.includes('@') && (
            <label className="text-secondary flex items-center justify-between gap-2 text-xs">
              {returnLabel}
              <select
                aria-label={returnLabel}
                className="border-secondary bg-primary h-8 rounded-md border px-2 text-sm"
                onChange={(e) =>
                  setReturnStep(e.target.value as '' | 'merge' | 'verify')
                }
                value={returnStep}
              >
                <option value="">None</option>
                <option value="verify">Verify</option>
                <option value="merge">Merge</option>
              </select>
            </label>
          )}
          <Textarea
            aria-label="Note"
            onChange={(e) => setNote(e.target.value)}
            placeholder="What should they do? (optional)"
            rows={2}
            value={note}
          />
          <p className="text-tertiary text-xs">
            Open questions to people close as withdrawn.
          </p>
          <div className="flex gap-2">
            <Button
              className="flex-1"
              disabled={handOff.isPending || !(toAgent ? agentSlug : assignee)}
              size="sm"
              type="submit"
            >
              Hand off
            </Button>
            {isPerson && task.assignee && !toAgent && (
              <Button
                disabled={handOff.isPending}
                onClick={() => send(null)}
                size="sm"
                type="button"
                variant="outline"
              >
                Unassign
              </Button>
            )}
          </div>
          {handOff.error && (
            <p className="text-danger text-xs" role="alert">
              {errorMessage(handOff.error)}
            </p>
          )}
        </form>
      </PopoverContent>
    </Popover>
  )
}

/** Any member takes an unassigned ticket for themselves. */
export function TakeButton({
  orgSlug,
  task,
}: {
  orgSlug: string
  task: Ticket
}) {
  const { user } = useAuth()
  const take = useTicketMutation(
    orgSlug,
    task.short_id,
    (body: TicketHandOff) => handOffTicket(orgSlug, task.short_id, body),
  )
  if (task.status === 'closed' || !isUnassigned(task) || !user?.email)
    return null
  const email = user.email
  return (
    <>
      <Button
        disabled={take.isPending}
        onClick={() =>
          take.mutate({
            assignee: email,
            assignee_kind: 'person',
            only_unassigned: true,
          })
        }
        size="sm"
        title="Assign this ticket to me"
        variant="outline"
      >
        Take
      </Button>
      {take.error && (
        <span className="text-danger text-xs" role="alert">
          {errorMessage(take.error)}
        </span>
      )}
    </>
  )
}

import { type ReactNode, useState } from 'react'

import { decideTicketStage, overrideTicketStage } from '@/api/endpoints'
import {
  errorMessage,
  useTicketMutation,
} from '@/components/agents/taskQueries'
import { Button } from '@/components/ui/button'
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover'
import { Textarea } from '@/components/ui/textarea'
import { useAuth } from '@/hooks/useAuth'
import { useHasPermission } from '@/hooks/useHasPermission'

import { isGate, labelOf, useProcessStage } from './initiativeData'

/**
 * Yes and No for the person who decides the stage of a ticket (ADR 0039),
 * and Override for an administrator who does not. Others see nothing. When
 * the stage is no gate, `children`: the actions of any other ticket.
 */
export function GateActions({
  assignee,
  children,
  initiative,
  orgSlug,
  shortId,
  skipped,
  stage: name,
}: {
  /** Decides when the stage has no role. */
  assignee?: null | string
  children?: ReactNode
  /** The key of the initiative. */
  initiative?: null | string
  orgSlug: string
  shortId: string
  /** The gates that a fact moved the ticket past. */
  skipped?: null | string[]
  stage: unknown
}) {
  const { user } = useAuth()
  const canOverride = useHasPermission('initiative:override', orgSlug)
  const process = useProcessStage(orgSlug, initiative, name)
  if (process === null) return null
  if (!process || !isGate(process.stage)) return children
  const { approver = assignee, next, stage } = process
  // The work after a skipped gate is done: only the decisions are left.
  const isSkipped = skipped?.includes(stage.stage)
  const left = skipped?.find((s) => s !== stage.stage)
  // After the last stage, a yes goes to a gate that a fact skipped.
  const to = isSkipped ? left : (next?.stage ?? left)
  const forward = to ? `Go to ${labelOf(to)}` : 'Close it as done'
  const decide = (decision: 'no' | 'yes') => (note: string) =>
    decideTicketStage(orgSlug, shortId, {
      decision,
      note: note || null,
      stage: stage.stage,
    })
  if (user?.email && user.email.toLowerCase() === approver?.toLowerCase())
    return (
      <>
        <AnswerButton
          confirm={forward}
          label="Yes"
          orgSlug={orgSlug}
          run={decide('yes')}
          shortId={shortId}
          variant="default"
        />
        <AnswerButton
          confirm={
            stage.on_no ? `Back to ${labelOf(stage.on_no)}` : 'Close the ticket'
          }
          label="No"
          orgSlug={orgSlug}
          run={decide('no')}
          shortId={shortId}
        />
      </>
    )
  if (!canOverride) return null
  return (
    <AnswerButton
      confirm={forward}
      label="Override"
      orgSlug={orgSlug}
      required
      run={(reason) =>
        overrideTicketStage(orgSlug, shortId, { reason, stage: stage.stage })
      }
      shortId={shortId}
    />
  )
}

function AnswerButton({
  confirm,
  label,
  orgSlug,
  required,
  run,
  shortId,
  variant = 'outline',
}: {
  /** What occurs: the label of the button that sends the answer. */
  confirm: string
  label: string
  orgSlug: string
  required?: boolean
  run: (note: string) => Promise<unknown>
  shortId: string
  variant?: 'default' | 'outline'
}) {
  const [open, setOpen] = useState(false)
  const [note, setNote] = useState('')
  const answer = useTicketMutation(orgSlug, shortId, run)
  return (
    <Popover
      onOpenChange={(next) => {
        setOpen(next)
        if (next) answer.reset()
      }}
      open={open}
    >
      <PopoverTrigger asChild>
        <Button size="sm" variant={variant}>
          {label}
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-80">
        <form
          className="flex flex-col gap-2"
          onSubmit={(e) => {
            e.preventDefault()
            answer.mutate(note.trim(), {
              onSuccess: () => {
                setOpen(false)
                setNote('')
              },
            })
          }}
        >
          <Textarea
            aria-label={required ? 'Reason' : 'Note'}
            onChange={(e) => setNote(e.target.value)}
            placeholder={
              required
                ? 'Why do you decide in place of the approver?'
                : 'Why (optional). The next holder reads it.'
            }
            required={required}
            rows={3}
            value={note}
          />
          {answer.error && (
            <span className="text-danger text-xs" role="alert">
              {errorMessage(answer.error)}
            </span>
          )}
          <Button
            disabled={answer.isPending || (required && !note.trim())}
            size="sm"
            type="submit"
          >
            {confirm}
          </Button>
        </form>
      </PopoverContent>
    </Popover>
  )
}

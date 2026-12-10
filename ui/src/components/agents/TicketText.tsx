import { useState } from 'react'

import { Pencil } from 'lucide-react'

import { updateTicket } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { useAuth } from '@/hooks/useAuth'
import { useHasPermission } from '@/hooks/useHasPermission'
import type { Ticket, TicketUpdate } from '@/types'

import { errorMessage, useTicketMutation } from './taskQueries'

type Field = 'description' | 'title'

/**
 * Whether the caller can change the title and the description: the
 * owner, the assignee, or anyone with `ticket:manage`, while the ticket
 * is not closed. An agent ticket changes only before its agent claims
 * it, because the agent works from the text that it read.
 */
export function useCanEditText(orgSlug: string, task: Ticket): boolean {
  const { user } = useAuth()
  const canManage = useHasPermission('ticket:manage', orgSlug)
  if (task.status === 'closed') return false
  if (task.assignee_kind === 'agent' && !UNCLAIMED.has(task.status))
    return false
  const me = user?.email?.toLowerCase()
  const party =
    !!me && [task.owner, task.assignee].some((e) => e?.toLowerCase() === me)
  return canManage || party
}

const UNCLAIMED = new Set<Ticket['status']>(['held', 'queued'])

/** A small pencil button that opens an editor. */
export function EditButton({
  label,
  onClick,
}: {
  label: string
  onClick: (open: true) => void
}) {
  return (
    <Button
      aria-label={label}
      className="text-tertiary hover:text-primary mt-0.5 size-7 shrink-0"
      onClick={() => onClick(true)}
      size="icon"
      title={label}
      type="button"
      variant="ghost"
    >
      <Pencil className="size-3.5" />
    </Button>
  )
}

/** The edit button and form for the description card. */
export function TicketDescriptionEditor({
  onClose,
  orgSlug,
  task,
}: {
  onClose: () => void
  orgSlug: string
  task: Ticket
}) {
  return (
    <TextForm
      field="description"
      onClose={onClose}
      orgSlug={orgSlug}
      task={task}
    />
  )
}

/** The title of a ticket, with an edit control for those who can. */
export function TicketTitle({
  orgSlug,
  task,
}: {
  orgSlug: string
  task: Ticket
}) {
  return (
    <TextEditor
      field="title"
      key={`${orgSlug}/${task.short_id}`}
      orgSlug={orgSlug}
      task={task}
    />
  )
}

function TextEditor({
  field,
  orgSlug,
  task,
}: {
  field: Field
  orgSlug: string
  task: Ticket
}) {
  const [editing, setEditing] = useState(false)
  const canEdit = useCanEditText(orgSlug, task)
  if (editing)
    return (
      <TextForm
        field={field}
        onClose={() => setEditing(false)}
        orgSlug={orgSlug}
        task={task}
      />
    )
  return (
    <div className="flex min-w-0 flex-1 items-start gap-1.5">
      <h2 className="min-w-0 text-lg font-medium text-pretty">{task.title}</h2>
      {canEdit && <EditButton label="Edit title" onClick={setEditing} />}
    </div>
  )
}

function TextForm({
  field,
  onClose,
  orgSlug,
  task,
}: {
  field: Field
  onClose: () => void
  orgSlug: string
  task: Ticket
}) {
  const [draft, setDraft] = useState(task[field])
  const save = useTicketMutation(orgSlug, task.short_id, (body: TicketUpdate) =>
    updateTicket(orgSlug, task.short_id, body),
  )
  const text = field === 'title' ? draft.trim() : draft
  const label = field === 'title' ? 'Title' : 'Description'
  // An edit clears the error of the last save.
  const change = (value: string) => {
    save.reset()
    setDraft(value)
  }
  return (
    <form
      className="flex min-w-0 flex-1 flex-col gap-2"
      onSubmit={(e) => {
        e.preventDefault()
        if (text === task[field]) return onClose()
        save.mutate({ [field]: text }, { onSuccess: onClose })
      }}
    >
      {field === 'title' ? (
        <Input
          aria-label={label}
          autoFocus
          className="text-lg font-medium"
          onChange={(e) => change(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Escape') onClose()
          }}
          readOnly={save.isPending}
          value={draft}
        />
      ) : (
        <Textarea
          aria-label={label}
          autoFocus
          className="min-h-60 font-mono text-sm"
          onChange={(e) => change(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Escape') onClose()
          }}
          readOnly={save.isPending}
          value={draft}
        />
      )}
      <div className="flex flex-wrap items-center gap-1.5">
        <Button
          disabled={save.isPending || !text.trim()}
          size="sm"
          type="submit"
        >
          Save
        </Button>
        <Button onClick={onClose} size="sm" type="button" variant="ghost">
          Cancel
        </Button>
        {save.error && (
          <span className="text-danger text-xs" role="alert">
            {errorMessage(save.error)}
          </span>
        )}
      </div>
    </form>
  )
}

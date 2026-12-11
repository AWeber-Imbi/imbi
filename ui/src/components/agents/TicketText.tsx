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

/** The form for a Markdown custom field, saved in `custom_fields`. */
export function TicketCustomFieldEditor({
  fieldKey,
  label,
  onClose,
  orgSlug,
  task,
}: {
  fieldKey: string
  label: string
  onClose: () => void
  orgSlug: string
  task: Ticket
}) {
  const value = task.custom_fields?.[fieldKey]
  return (
    <TextForm
      clearable
      initial={value == null ? '' : String(value)}
      label={label}
      multiline
      onClose={onClose}
      orgSlug={orgSlug}
      task={task}
      // An empty value is null, which clears the field.
      toBody={(text) => ({
        custom_fields: { [fieldKey]: text.trim() ? text : null },
      })}
    />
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
      initial={task.description}
      label="Description"
      multiline
      onClose={onClose}
      orgSlug={orgSlug}
      task={task}
      toBody={(description) => ({ description })}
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
      key={`${orgSlug}/${task.short_id}`}
      orgSlug={orgSlug}
      task={task}
    />
  )
}

function TextEditor({ orgSlug, task }: { orgSlug: string; task: Ticket }) {
  const [editing, setEditing] = useState(false)
  const canEdit = useCanEditText(orgSlug, task)
  if (editing)
    return (
      <TextForm
        initial={task.title}
        label="Title"
        onClose={() => setEditing(false)}
        orgSlug={orgSlug}
        task={task}
        toBody={(title) => ({ title })}
      />
    )
  return (
    <div className="flex min-w-0 flex-1 items-start gap-1.5">
      <h2 className="min-w-0 text-lg font-medium text-pretty">{task.title}</h2>
      {canEdit && <EditButton label="Edit title" onClick={setEditing} />}
    </div>
  )
}

/**
 * A one-line (title) or Markdown text form. `toBody` turns the text
 * into the update; Save sends it, unless the text is unchanged.
 */
function TextForm({
  clearable = false,
  initial,
  label,
  multiline = false,
  onClose,
  orgSlug,
  task,
  toBody,
}: {
  /** Save an empty value too, which clears the field. */
  clearable?: boolean
  initial: string
  label: string
  multiline?: boolean
  onClose: () => void
  orgSlug: string
  task: Ticket
  toBody: (text: string) => TicketUpdate
}) {
  const [draft, setDraft] = useState(initial)
  const save = useTicketMutation(orgSlug, task.short_id, (body: TicketUpdate) =>
    updateTicket(orgSlug, task.short_id, body),
  )
  const text = multiline ? draft : draft.trim()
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
        if (text === initial) return onClose()
        save.mutate(toBody(text), { onSuccess: onClose })
      }}
    >
      {!multiline ? (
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
          disabled={save.isPending || (!clearable && !text.trim())}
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

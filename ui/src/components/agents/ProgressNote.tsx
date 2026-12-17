import { useState } from 'react'

import { setTicketProgressNote } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useAuth } from '@/hooks/useAuth'
import { cn } from '@/lib/utils'

import { errorMessage, useTicketMutation } from './taskQueries'

const MAX = 120

/**
 * The short progress note of a person ticket ("exploring"). Its owner
 * and its assignee can edit it while the ticket is open; others read it.
 */
interface Props {
  /** Extra classes of the Add progress note / Edit note button. */
  buttonClassName?: string
  orgSlug: string
  task: {
    assignee?: null | string
    assignee_kind: string
    owner?: null | string
    progress_note?: null | string
    short_id: string
    status: string
  }
}

export function ProgressNote(props: Props) {
  // The key keeps a draft with its ticket when a parent reuses the slot.
  return (
    <ProgressNoteEditor
      key={`${props.orgSlug}/${props.task.short_id}`}
      {...props}
    />
  )
}

function ProgressNoteEditor({ buttonClassName, orgSlug, task }: Props) {
  const { user } = useAuth()
  const [draft, setDraft] = useState<null | string>(null)
  const save = useTicketMutation(
    orgSlug,
    task.short_id,
    (note: null | string) =>
      setTicketProgressNote(orgSlug, task.short_id, note),
  )
  if (task.assignee_kind !== 'person') return null
  const me = user?.email?.toLowerCase()
  const canEdit =
    task.status !== 'closed' &&
    !!me &&
    [task.owner, task.assignee].some((e) => e?.toLowerCase() === me)
  const note = task.progress_note

  if (draft === null)
    return note || canEdit ? (
      <span className="text-secondary inline-flex items-center gap-1.5 text-[13px]">
        {note && <span className="italic">{note}</span>}
        {canEdit && (
          <button
            className={cn(
              'text-tertiary hover:text-primary text-xs underline underline-offset-2',
              buttonClassName,
            )}
            onClick={() => {
              save.reset()
              setDraft(note ?? '')
            }}
            type="button"
          >
            {note ? 'Edit note' : 'Add progress note'}
          </button>
        )}
      </span>
    ) : null

  const text = draft.trim()
  return (
    <form
      className="inline-flex flex-wrap items-center gap-1.5"
      onSubmit={(e) => {
        e.preventDefault()
        save.mutate(text || null, { onSuccess: () => setDraft(null) })
      }}
    >
      <Input
        aria-label="Progress note"
        autoFocus
        className="h-7 w-64 text-[13px]"
        maxLength={MAX}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Escape') setDraft(null)
        }}
        placeholder="What is happening now?"
        value={draft}
      />
      <Button disabled={save.isPending} size="sm" type="submit">
        {text ? 'Save' : 'Clear'}
      </Button>
      <Button
        onClick={() => setDraft(null)}
        size="sm"
        type="button"
        variant="ghost"
      >
        Cancel
      </Button>
      {save.error && (
        <span className="text-danger text-xs" role="alert">
          {errorMessage(save.error)}
        </span>
      )}
    </form>
  )
}

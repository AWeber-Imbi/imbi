import { useRef, useState } from 'react'

import { Loader2, Paperclip, Trash2, Upload } from 'lucide-react'

import {
  addTicketAttachment,
  getTicketAttachmentUrl,
  removeTicketAttachment,
} from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { IconTooltip } from '@/components/ui/tooltip'
import { formatBytes } from '@/lib/formatBytes'
import type { Ticket, TicketAttachment } from '@/types'

import {
  errorMessage,
  useCanChangeTicket,
  useTicketAttachments,
  useTicketMutation,
} from './taskQueries'

/** The files of a ticket: attach, open or download, and remove. */
export function TicketAttachmentsTab({
  orgSlug,
  task,
}: {
  orgSlug: string
  task: Ticket
}) {
  // An archived task is sealed: its files cannot change.
  const editable = useCanChangeTicket(orgSlug, task) && !task.log_archived_at
  const input = useRef<HTMLInputElement>(null)
  const [removing, setRemoving] = useState<null | TicketAttachment>(null)
  const files = useTicketAttachments(orgSlug, task.short_id)
  const add = useTicketMutation(
    orgSlug,
    task.short_id,
    async (picked: File[]) => {
      // One at a time, so the files keep the order of the selection.
      for (const file of picked)
        await addTicketAttachment(orgSlug, task.short_id, file)
    },
  )
  const remove = useTicketMutation(orgSlug, task.short_id, (id: string) =>
    removeTicketAttachment(orgSlug, task.short_id, id),
  )
  return (
    <div>
      <div className="border-tertiary flex items-center gap-3 border-b px-6 py-3">
        <span className="text-tertiary text-xs">
          Files attached to this ticket
        </span>
        <span className="ml-auto">
          {editable && (
            <>
              <input
                aria-label="Files to attach"
                className="hidden"
                multiple
                onChange={(e) => {
                  const picked = [...(e.target.files ?? [])]
                  e.target.value = ''
                  if (picked.length) add.mutate(picked)
                }}
                ref={input}
                type="file"
              />
              <Button
                disabled={add.isPending}
                onClick={() => input.current?.click()}
                size="sm"
                variant="outline"
              >
                {add.isPending ? (
                  <Loader2 className="animate-spin" data-icon="inline-start" />
                ) : (
                  <Upload data-icon="inline-start" />
                )}
                {add.isPending ? 'Uploading' : 'Attach files'}
              </Button>
            </>
          )}
        </span>
      </div>
      {[files.error, add.error, remove.error].map(
        (error, i) =>
          error && (
            <p className="text-danger px-6 py-3 text-sm" key={i} role="alert">
              {errorMessage(error)}
            </p>
          ),
      )}
      <ul aria-label="Attachments">
        {(files.data ?? []).map((f) => (
          <li
            className="border-tertiary flex items-center gap-4 border-b px-6 py-3"
            key={f.id}
          >
            <Paperclip className="text-tertiary size-4 shrink-0" />
            <a
              className="min-w-0 flex-1 truncate text-sm font-medium hover:underline"
              href={getTicketAttachmentUrl(orgSlug, task.short_id, f.id)}
              rel="noopener noreferrer"
              target="_blank"
            >
              {f.filename}
            </a>
            <span className="text-tertiary shrink-0 text-xs">
              {formatBytes(f.size)} · {f.uploaded_by} ·{' '}
              <RelativeTime value={f.created_at} />
            </span>
            {editable && (
              <IconTooltip label="Remove">
                <Button
                  aria-label={`Remove ${f.filename}`}
                  disabled={remove.isPending}
                  onClick={() => setRemoving(f)}
                  size="sm"
                  variant="ghost"
                >
                  <Trash2 className="size-3.5" />
                </Button>
              </IconTooltip>
            )}
          </li>
        ))}
      </ul>
      {files.data?.length === 0 && (
        <p className="text-tertiary px-6 py-10 text-center text-sm">
          No attachments.
        </p>
      )}
      <ConfirmDialog
        confirmLabel="Remove file"
        description="Imbi deletes the file. You cannot undo this."
        onCancel={() => setRemoving(null)}
        onConfirm={() => {
          if (removing) remove.mutate(removing.id)
          setRemoving(null)
        }}
        open={!!removing}
        title={`Remove ${removing?.filename ?? 'file'}?`}
      />
    </div>
  )
}

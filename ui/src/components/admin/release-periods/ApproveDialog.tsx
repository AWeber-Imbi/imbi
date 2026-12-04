import { useState } from 'react'

import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { FormField } from '@/components/ui/form-field'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'

/**
 * Asks for the reason that every approval needs. One change can also name
 * the Release tag that it ships as.
 */
export function ApproveDialog({
  count,
  isSaving,
  onApprove,
  onClose,
  tag: initialTag,
}: {
  count: number
  isSaving: boolean
  onApprove: (reason: string, tag: null | string) => void
  onClose: () => void
  tag?: null | string
}) {
  const [reason, setReason] = useState('')
  const [tag, setTag] = useState(initialTag ?? '')
  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>
            {count === 1 ? 'Approve this change' : `Approve ${count} changes`}
          </DialogTitle>
          <DialogDescription>
            An approval covers the exact commit only. A new commit needs a new
            approval. A Release tag also covers the commit that the release
            build tags with it.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4 p-6">
          {count === 1 && (
            <FormField htmlFor="approval-tag" label="Release tag">
              <Input
                id="approval-tag"
                onChange={(e) => setTag(e.target.value)}
                placeholder="For example v2.45.3"
                value={tag}
              />
            </FormField>
          )}
          <FormField htmlFor="approval-reason" label="Reason" required>
            <Textarea
              id="approval-reason"
              onChange={(e) => setReason(e.target.value)}
              placeholder="Why this change is safe to ship during the freeze"
              value={reason}
            />
          </FormField>
        </div>
        <DialogFooter>
          <Button onClick={onClose} variant="outline">
            Cancel
          </Button>
          <Button
            disabled={isSaving || !reason.trim()}
            onClick={() => onApprove(reason.trim(), tag.trim() || null)}
          >
            Approve
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

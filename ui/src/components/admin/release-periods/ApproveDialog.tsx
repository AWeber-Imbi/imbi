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
import { Textarea } from '@/components/ui/textarea'

/** Asks for the reason that every approval needs. */
export function ApproveDialog({
  count,
  isSaving,
  onApprove,
  onClose,
}: {
  count: number
  isSaving: boolean
  onApprove: (reason: string) => void
  onClose: () => void
}) {
  const [reason, setReason] = useState('')
  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>
            {count === 1 ? 'Approve this change' : `Approve ${count} changes`}
          </DialogTitle>
          <DialogDescription>
            An approval covers the exact commit only. A new commit needs a new
            approval.
          </DialogDescription>
        </DialogHeader>
        <div className="p-6">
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
            onClick={() => onApprove(reason.trim())}
          >
            Approve
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

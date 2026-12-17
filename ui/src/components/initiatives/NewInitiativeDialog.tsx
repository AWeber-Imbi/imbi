import { useNavigate } from 'react-router-dom'

import { createInitiative } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import type { InitiativeWrite } from '@/types'

import { initiativePath, useInitiativeMutation } from './initiativeData'
import { InitiativeForm } from './InitiativeForm'

/** Make an initiative, and open it. */
export function NewInitiativeDialog({
  onClose,
  orgSlug,
}: {
  onClose: () => void
  orgSlug: string
}) {
  const navigate = useNavigate()
  const create = useInitiativeMutation(orgSlug, (body: InitiativeWrite) =>
    createInitiative(orgSlug, body),
  )
  return (
    <Dialog onOpenChange={(o) => !o && !create.isPending && onClose()} open>
      <DialogContent className="max-h-[calc(100vh-48px)] max-w-2xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle>New initiative</DialogTitle>
          <DialogDescription>
            A named body of work that tickets belong to.
          </DialogDescription>
        </DialogHeader>
        <div className="p-6 pt-4">
          <InitiativeForm
            footer={(ready) => (
              <div className="flex justify-end gap-2">
                <Button
                  disabled={create.isPending}
                  onClick={onClose}
                  type="button"
                  variant="outline"
                >
                  Cancel
                </Button>
                <Button disabled={!ready || create.isPending} type="submit">
                  Create initiative
                </Button>
              </div>
            )}
            onSubmit={(draft) =>
              create.mutate(draft as InitiativeWrite, {
                onSuccess: (made) => navigate(initiativePath(made.key)),
              })
            }
            orgSlug={orgSlug}
          />
        </div>
      </DialogContent>
    </Dialog>
  )
}

import { useState } from 'react'

import { useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { addTicketsToInitiative, type TicketListParams } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'

import { useInitiativeMutation } from './initiativeData'
import { InitiativePicker } from './parts'

const tickets = (n: number) =>
  plural(n, { one: '# ticket', other: '# tickets' })

/** Move each ticket that the list filters find to an initiative. */
export function AddToInitiativeDialog({
  count,
  filters,
  onClose,
  orgSlug,
}: {
  /** The tickets that the list shows with the filters, if known. */
  count?: number
  filters: TicketListParams
  onClose: () => void
  orgSlug: string
}) {
  const queryClient = useQueryClient()
  const [key, setKey] = useState('')
  const add = useInitiativeMutation(orgSlug, (to: string) =>
    addTicketsToInitiative(orgSlug, to, filters),
  )
  return (
    <Dialog onOpenChange={(o) => !o && !add.isPending && onClose()} open>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>
            Add {count === undefined ? 'these tickets' : tickets(count)} to an
            initiative
          </DialogTitle>
          <DialogDescription>
            This moves every ticket that the filters find, with its subtickets,
            also from a different initiative.
          </DialogDescription>
        </DialogHeader>
        <div className="p-6">
          <InitiativePicker
            none={null}
            onChange={setKey}
            orgSlug={orgSlug}
            value={key}
          />
        </div>
        <DialogFooter>
          <Button
            disabled={add.isPending}
            onClick={onClose}
            type="button"
            variant="outline"
          >
            Cancel
          </Button>
          <Button
            disabled={!key || add.isPending}
            onClick={() =>
              add.mutate(key, {
                onSuccess: ({ moved, skipped }) => {
                  toast.success(
                    `Moved ${tickets(moved)} to ${key}.${
                      skipped
                        ? ` ${tickets(skipped)} did not move, because the parent did not.`
                        : ''
                    }`,
                  )
                  void queryClient.invalidateQueries({
                    queryKey: queryKeys.tickets(orgSlug),
                  })
                  onClose()
                },
              })
            }
          >
            Add to initiative
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

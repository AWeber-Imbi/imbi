import { useState } from 'react'

import { setInitiativeStatus } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { useHasPermission } from '@/hooks/useHasPermission'
import { plural } from '@/lib/plural'
import type { Initiative } from '@/types'

import { useInitiativeMutation } from './initiativeData'

/** The buttons that change the status of an initiative. */
export function StatusActions({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const canWrite = useHasPermission('initiative:write', orgSlug)
  const canCancel = useHasPermission('initiative:cancel', orgSlug)
  const [confirming, setConfirming] = useState(false)
  const { key, open_tickets: open, status } = initiative
  // The API refuses a cancel when more tickets are open than the person
  // saw. A message says so, and the dialog shows the new number the next
  // time that it opens.
  const change = useInitiativeMutation(orgSlug, (to: Initiative['status']) =>
    setInitiativeStatus(orgSlug, key, to, to === 'cancelled' ? open : 0),
  )
  const button = (label: string, onClick: () => void, disabled = false) => (
    <Button
      disabled={disabled || change.isPending}
      onClick={onClick}
      size="sm"
      variant="outline"
    >
      {label}
    </Button>
  )
  return (
    <>
      {status === 'active' &&
        canWrite &&
        open === 0 &&
        button('Mark as done', () => change.mutate('done'))}
      {status === 'active' &&
        canCancel &&
        button('Cancel initiative', () => setConfirming(true))}
      {(status === 'done' ? canWrite : status === 'cancelled' && canCancel) &&
        button('Make active', () => change.mutate('active'))}
      <ConfirmDialog
        cancelLabel="Keep it"
        confirmLabel="Cancel initiative"
        description={
          open
            ? `This closes ${plural(open, {
                one: '# open ticket',
                other: '# open tickets',
              })} as cancelled. To keep a ticket, first move it to a different initiative.`
            : 'It has no open tickets.'
        }
        onCancel={() => setConfirming(false)}
        onConfirm={() => change.mutate('cancelled')}
        open={confirming}
        title={`Cancel ${initiative.name}?`}
      />
    </>
  )
}

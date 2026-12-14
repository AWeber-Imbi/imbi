import { useMutation, useQueryClient } from '@tanstack/react-query'

import { updateOrganization } from '@/api/endpoints'
import { Alert } from '@/components/ui/alert'
import { Checkbox } from '@/components/ui/checkbox'
import { Label } from '@/components/ui/label'
import { useOrganization } from '@/contexts/OrganizationContext'
import {
  OPERATIONS_LOG_ENTRY_TYPES,
  type OperationsLogEntryType,
} from '@/types'

// The operations log entry types that need a ticket. Each change saves at
// once; while it saves, the boxes show the value being saved.
export function OpsLogTicketSettings() {
  const { selectedOrganization } = useOrganization()
  const queryClient = useQueryClient()
  const mutation = useMutation({
    mutationFn: (next: OperationsLogEntryType[]) =>
      updateOrganization(selectedOrganization?.slug ?? '', [
        { op: 'replace', path: '/opslog_ticket_required', value: next },
      ]),
    // Awaited, so the boxes keep the saved value until the refetch lands.
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ['organizations'] }),
  })
  const required = mutation.isPending
    ? mutation.variables
    : (selectedOrganization?.opslog_ticket_required ?? [])

  const toggle = (type: OperationsLogEntryType, checked: boolean) => {
    const next = OPERATIONS_LOG_ENTRY_TYPES.filter((t) =>
      t === type ? checked : required.includes(t),
    )
    mutation.mutate(next)
  }

  return (
    <div className="space-y-3">
      <div>
        <h2 className="text-primary text-base font-medium">
          Operations log tickets
        </h2>
        <p className="text-secondary mt-1 max-w-xl text-sm">
          A new operations log entry of these types must have a ticket.
        </p>
      </div>
      {mutation.isError && (
        <Alert variant="danger">Failed to save the ticket requirement.</Alert>
      )}
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-5">
        {OPERATIONS_LOG_ENTRY_TYPES.map((type) => (
          <Label className="flex items-center gap-2 font-normal" key={type}>
            <Checkbox
              checked={required.includes(type)}
              disabled={mutation.isPending}
              onCheckedChange={(checked) => toggle(type, checked === true)}
            />
            {type}
          </Label>
        ))}
      </div>
    </div>
  )
}

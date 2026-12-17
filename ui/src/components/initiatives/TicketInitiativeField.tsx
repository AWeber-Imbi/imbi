import { Link } from 'react-router-dom'

import { useQueryClient } from '@tanstack/react-query'

import { setTicketInitiative } from '@/api/endpoints'
import {
  errorMessage,
  useTicketMutation,
} from '@/components/agents/taskQueries'
import { queryKeys } from '@/lib/queryKeys'
import type { Ticket } from '@/types'

import { initiativePath } from './initiativeData'
import { InitiativePicker } from './parts'

/** The initiative of a ticket, and a picker to change it. */
export function TicketInitiativeField({
  editable,
  orgSlug,
  task,
}: {
  editable: boolean
  orgSlug: string
  task: Ticket
}) {
  const queryClient = useQueryClient()
  const move = useTicketMutation(
    orgSlug,
    task.short_id,
    async (key: null | string) => {
      await setTicketInitiative(orgSlug, task.short_id, key)
      // The numbers of tickets of both initiatives change.
      void queryClient.invalidateQueries({
        queryKey: queryKeys.initiatives(orgSlug),
      })
    },
  )
  const { initiative } = task
  return (
    <>
      {editable && (
        <InitiativePicker
          className="h-8 w-full max-w-60 font-sans"
          disabled={move.isPending}
          onChange={(key) => move.mutate(key || null)}
          orgSlug={orgSlug}
          value={initiative?.key ?? ''}
        />
      )}
      {initiative ? (
        <Link
          className="block font-sans text-xs text-info"
          to={initiativePath(initiative.key)}
        >
          {editable ? `Open ${initiative.key}` : initiative.name}
        </Link>
      ) : (
        !editable && '—'
      )}
      {move.error && (
        <span className="block text-xs text-danger" role="alert">
          {errorMessage(move.error)}
        </span>
      )}
    </>
  )
}

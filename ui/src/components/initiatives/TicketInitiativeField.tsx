import { Link } from 'react-router-dom'

import { setTicketInitiative } from '@/api/endpoints'
import {
  errorMessage,
  useTicketMutation,
  useTicketRelations,
} from '@/components/agents/taskQueries'
import { useHasPermission } from '@/hooks/useHasPermission'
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
  const move = useTicketMutation(orgSlug, task.short_id, (key: null | string) =>
    setTicketInitiative(orgSlug, task.short_id, key),
  )
  // Without it, the picker has no choice but "No initiative".
  const canRead = useHasPermission('initiative:read', orgSlug)
  const { data: relations } = useTicketRelations(orgSlug, task.short_id)
  const parent = relations?.parent
  const { initiative } = task
  // A ticket with a parent has the initiative of the parent.
  const canMove = editable && canRead && !!relations && !parent
  return (
    <>
      {canMove && (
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
          className="text-info block font-sans text-xs"
          to={initiativePath(initiative.key)}
        >
          {canMove ? `Open ${initiative.key}` : initiative.name}
        </Link>
      ) : (
        !canMove && '—'
      )}
      {parent && (
        <span className="text-tertiary block font-sans text-xs">
          From {parent.short_id}, its parent
        </span>
      )}
      {move.error && (
        <span className="text-danger block text-xs" role="alert">
          {errorMessage(move.error)}
        </span>
      )}
    </>
  )
}

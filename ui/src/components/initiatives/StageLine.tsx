import { Link } from 'react-router-dom'

import { Button } from '@/components/ui/button'
import { StatusBadge } from '@/components/ui/status-badge'
import { UserIdentity } from '@/components/ui/user-identity'
import type { TicketDetail } from '@/types'

import {
  initiativePath,
  labelOf,
  useInitiative,
  useProcessStage,
} from './initiativeData'
import { factText } from './stageTable'

/** Where a ticket is in its process, and who must decide. */
export function StageLine({
  orgSlug,
  task,
}: {
  orgSlug: string
  task: Pick<
    TicketDetail,
    'assignee' | 'custom_fields' | 'initiative' | 'skipped_gates' | 'status'
  >
}) {
  const key = task.status === 'closed' ? null : task.initiative?.key
  const process = useProcessStage(orgSlug, key, task.custom_fields.stage)
  // The same request as the stage: the actions wait for it.
  const loaded = useInitiative(orgSlug, process === null ? (key ?? '') : '')
  if (process === null && loaded.isError && !loaded.data)
    return (
      <div className="text-warning flex items-center gap-2 text-sm">
        Imbi could not load the process of this ticket.
        <Button onClick={() => loaded.refetch()} size="sm" variant="outline">
          Try again
        </Button>
      </div>
    )
  if (!process || !task.initiative) return null
  const { at, stage, stages } = process
  const role = stage.approver?.role
  const fact = factText(stage)
  const skipped = task.skipped_gates?.filter((s) => s !== stage.stage)
  return (
    <div className="text-secondary flex flex-wrap items-center gap-2 text-sm">
      <span className="text-tertiary">
        Stage {at + 1} of {stages.length}
      </span>
      <Link
        className="text-primary font-medium hover:underline"
        to={initiativePath(task.initiative.key, 'process', stage.stage)}
      >
        {labelOf(stage.stage)}
      </Link>
      {fact && <span>until {fact}</span>}
      {!!skipped?.length && (
        <StatusBadge status="warning">
          Needs a decision before it closes: {skipped.map(labelOf).join(', ')}
        </StatusBadge>
      )}
      {task.status === 'needs_review' &&
        (task.assignee ? (
          <>
            <span>waits for</span>
            <UserIdentity
              email={task.assignee}
              linkToProfile={false}
              size="small"
            />
            {role && <span className="text-tertiary">({labelOf(role)})</span>}
          </>
        ) : (
          <StatusBadge status="warning">Nobody has the role {role}</StatusBadge>
        ))}
    </div>
  )
}

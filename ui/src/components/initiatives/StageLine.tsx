import { Link } from 'react-router-dom'

import { StatusBadge } from '@/components/ui/status-badge'
import { UserIdentity } from '@/components/ui/user-identity'
import type { Ticket } from '@/types'

import { initiativePath, labelOf, useProcessStage } from './initiativeData'

/** Where a ticket is in its process, and who must decide. */
export function StageLine({
  orgSlug,
  task,
}: {
  orgSlug: string
  task: Pick<Ticket, 'assignee' | 'custom_fields' | 'initiative' | 'status'>
}) {
  const process = useProcessStage(
    orgSlug,
    task.status === 'closed' ? null : task.initiative?.key,
    task.custom_fields.stage,
  )
  if (!process || !task.initiative) return null
  const { at, stage, stages } = process
  const role = stage.approver?.role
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

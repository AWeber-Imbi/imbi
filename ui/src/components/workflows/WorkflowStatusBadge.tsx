import { StatusBadge, type StatusKind } from '@/components/ui/status-badge'

import type { WorkflowStatus } from './types'

const KIND: Record<WorkflowStatus, StatusKind> = {
  active: 'success',
  draft: 'info',
  paused: 'neutral',
}

export const LABEL: Record<WorkflowStatus, string> = {
  active: 'Active',
  draft: 'Draft',
  paused: 'Paused',
}

export function WorkflowStatusBadge({ status }: { status: WorkflowStatus }) {
  return <StatusBadge status={KIND[status]}>{LABEL[status]}</StatusBadge>
}

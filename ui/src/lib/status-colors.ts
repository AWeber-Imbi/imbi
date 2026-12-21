import type { StatusKind } from '@/components/ui/status-badge'
import type { DeploymentStatus } from '@/types'

/** Map integration status strings to status kinds. */
const STATUS_KINDS: Record<string, StatusKind> = {
  active: 'success',
  deprecated: 'warning',
  evaluating: 'info',
  inactive: 'neutral',
  revoked: 'danger',
}

export function integrationStatusKind(
  status: null | string | undefined,
): StatusKind {
  return (status && STATUS_KINDS[status]) || 'neutral'
}

// Release lifecycle states for the project -> environment deployment edge.
// Keyed by the ``DeploymentStatus`` enum (the ``current_status`` recorded on
// the release -> environment edge), so the badges stay in lockstep with the
// backend enum.
export const DEPLOYMENT_STATUS: Record<
  DeploymentStatus,
  { kind: StatusKind; label: string; spin?: boolean }
> = {
  failed: { kind: 'danger', label: 'Failed' },
  in_progress: { kind: 'running', label: 'Deploying', spin: true },
  pending: { kind: 'pending', label: 'Queued' },
  rolled_back: { kind: 'danger', label: 'Rolled back' },
  success: { kind: 'success', label: 'Deployed' },
}

/** The text color of each status kind. */
export const STATUS_TEXT: Record<StatusKind, string> = {
  danger: 'text-danger',
  info: 'text-info',
  neutral: 'text-tertiary',
  pending: 'text-tertiary',
  running: 'text-info',
  success: 'text-success',
  warning: 'text-warning',
}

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
  { color: string; kind: StatusKind; label: string; spin?: boolean }
> = {
  failed: { color: 'text-danger', kind: 'danger', label: 'Failed' },
  in_progress: {
    color: 'text-warning',
    kind: 'running',
    label: 'Deploying',
    spin: true,
  },
  pending: { color: 'text-tertiary', kind: 'pending', label: 'Queued' },
  rolled_back: { color: 'text-warning', kind: 'warning', label: 'Rolled back' },
  success: { color: 'text-success', kind: 'success', label: 'Deployed' },
}

import type { StatusKind } from '@/components/ui/status-badge'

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

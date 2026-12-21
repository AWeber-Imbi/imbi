import type { StatusKind } from '@/components/ui/status-badge'
import type { ComponentStatus } from '@/types'

/**
 * Status kind (badge color and icon) per governance status.
 *
 * There is no "current" value. An unmarked package or version is the
 * absence of a mark, and the absence renders as an invitation to set
 * one ("Set status") rather than as a green badge asserting a review
 * that never happened.
 */
export const STATUS_KIND: Record<ComponentStatus, StatusKind> = {
  deprecated: 'warning',
  forbidden: 'danger',
}

export const STATUS_LABEL: Record<ComponentStatus, string> = {
  deprecated: 'Deprecated',
  forbidden: 'Forbidden',
}

/** The marks a status menu offers, strictest last. */
export const STATUS_OPTIONS: ComponentStatus[] = ['deprecated', 'forbidden']

export function statusKind(status: ComponentStatus) {
  return STATUS_KIND[status]
}

export function statusLabel(status: ComponentStatus) {
  return STATUS_LABEL[status]
}

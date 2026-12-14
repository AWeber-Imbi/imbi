import { StatusBadge, type StatusKind } from '@/components/ui/status-badge'
import type { MCPServer, MCPServerStatus } from '@/types'

// The list/detail pill folds `enabled` into the runtime status: a disabled
// server reads as "Disabled" regardless of its last health check.
type EffectiveStatus = 'disabled' | MCPServerStatus

const STATUS_META: Record<
  EffectiveStatus,
  { kind: StatusKind; label: string }
> = {
  degraded: { kind: 'warning', label: 'Degraded' },
  disabled: { kind: 'neutral', label: 'Disabled' },
  healthy: { kind: 'success', label: 'Healthy' },
  unknown: { kind: 'neutral', label: 'Not tested' },
  unreachable: { kind: 'danger', label: 'Unreachable' },
}

export function McpServerStatusPill({ server }: { server: MCPServer }) {
  const meta = STATUS_META[effectiveStatus(server)]
  return (
    <StatusBadge className="gap-1.5" status={meta.kind}>
      <span className="status-dot size-1.5 rounded-full bg-current" />
      {meta.label}
    </StatusBadge>
  )
}

/** The pill's label, for a facet or a sort. */
// eslint-disable-next-line react-refresh/only-export-components
export function mcpStatusLabel(server: MCPServer): string {
  return STATUS_META[effectiveStatus(server)].label
}

function effectiveStatus(server: MCPServer): EffectiveStatus {
  return server.enabled ? server.status : 'disabled'
}

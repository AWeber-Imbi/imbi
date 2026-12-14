import { StatusBadge } from '@/components/ui/status-badge'

/** Enabled or Disabled, in the agent list and on the agent page. */
export function AgentStatusBadge({ enabled }: { enabled: boolean }) {
  return (
    <StatusBadge status={enabled ? 'success' : 'neutral'}>
      {enabled ? 'Enabled' : 'Disabled'}
    </StatusBadge>
  )
}

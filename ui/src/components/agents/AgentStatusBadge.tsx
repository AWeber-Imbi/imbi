import { Badge } from '@/components/ui/badge'

/** Enabled or Disabled, in the agent list and on the agent page. */
export function AgentStatusBadge({ enabled }: { enabled: boolean }) {
  return (
    <Badge variant={enabled ? 'success' : 'neutral'}>
      {enabled ? 'Enabled' : 'Disabled'}
    </Badge>
  )
}

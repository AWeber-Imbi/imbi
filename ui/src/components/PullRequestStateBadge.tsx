import { StatusBadge } from '@/components/ui/status-badge'

/** The state of a pull request: `draft`, `merged`, `open`, or closed. */
export function PullRequestStateBadge({ state }: { state: string }) {
  if (state === 'draft')
    return <StatusBadge status="neutral">Draft</StatusBadge>
  if (state === 'merged') return <StatusBadge status="info">Merged</StatusBadge>
  if (state === 'open') return <StatusBadge status="success">Open</StatusBadge>
  return <StatusBadge status="danger">Closed</StatusBadge>
}

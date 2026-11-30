import { Link } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import { Lock } from 'lucide-react'

import {
  getReleasePeriodStatus,
  type ReleasePeriodStatus,
} from '@/api/releasePeriods'
import { formatDay } from '@/components/admin/release-periods/dates'
import { Alert } from '@/components/ui/alert'
import { useHasPermission } from '@/hooks/useHasPermission'
import { formatDate } from '@/lib/formatDate'

export const releasePeriodStatusKey = (orgSlug: string, projectId: string) =>
  ['releasePeriodStatus', orgSlug, projectId] as const

/** The project's environments in active release periods, now. */
export function useReleasePeriodStatus(orgSlug: string, projectId: string) {
  return useQuery({
    enabled: !!orgSlug && !!projectId,
    queryFn: ({ signal }) => getReleasePeriodStatus(orgSlug, projectId, signal),
    queryKey: releasePeriodStatusKey(orgSlug, projectId),
    staleTime: 60_000,
  }).data
}

/** "Holiday freeze, ends Dec 2" for every period that holds `status`. */
export const holdLabel = (status: ReleasePeriodStatus) =>
  status.periods.map((p) => `${p.name}, ends ${formatDay(p.ends)}`).join('; ')

/**
 * Banner for an environment in a sensitive release period: what holds
 * it and until when, and the approvals that let a change through.
 */
export function ReleasePeriodNotice({
  envName,
  orgSlug,
  projectId,
  status,
}: {
  envName: string
  orgSlug: string
  projectId: string
  status: ReleasePeriodStatus
}) {
  const isAdmin = useHasPermission('release_approval:write', orgSlug)
  const until = formatDay(
    status.periods.map((p) => p.ends).sort()[status.periods.length - 1],
  )
  const names = status.periods.map((p) => p.name).join(', ')
  return (
    <Alert
      icon={Lock}
      title={`Sensitive release period: ${names}`}
      variant="warning"
    >
      <p>
        {envName} is blocked until {until}. A change ships only with an admin
        approval for its exact commit; nothing is tagged until then.
      </p>
      {status.approvals.map((a) => (
        <p className="mt-1" key={a.id}>
          Approved: {a.tag || a.committish.slice(0, 7)} by {a.approved_by} on{' '}
          {formatDate(a.created_at)}: {a.reason}
        </p>
      ))}
      {isAdmin && (
        <Link
          className="mt-1 inline-block underline"
          to={`/admin/release-periods?project=${encodeURIComponent(projectId)}`}
        >
          Open the approval queue
        </Link>
      )}
    </Alert>
  )
}

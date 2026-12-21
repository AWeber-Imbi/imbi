import { useQuery } from '@tanstack/react-query'

import { listWorkflowVersions } from '@/api/endpoints'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { Sk } from '@/components/ui/skeleton'
import { StatusBadge } from '@/components/ui/status-badge'
import { UserIdentity } from '@/components/ui/user-identity'
import { useUserDisplayNames } from '@/hooks/useUserDisplayNames'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'

/** The saved versions of a workflow, newest first. */
export function VersionsTab({
  activeVersion,
  latestVersion,
  orgSlug,
  slug,
}: {
  activeVersion: null | number
  latestVersion: number
  orgSlug: string
  slug: string
}) {
  const { displayNames } = useUserDisplayNames()
  const versions = useQuery({
    queryFn: ({ signal }) => listWorkflowVersions(orgSlug, slug, signal),
    // A save adds a version, so the latest one is part of the key.
    queryKey: [
      ...queryKeys.workflow(orgSlug, slug),
      'versions',
      'all',
      latestVersion,
    ],
  })
  if (versions.error) {
    return (
      <ErrorBanner error={versions.error} title="Failed to load the versions" />
    )
  }
  if (!versions.data) return <Sk h={240} r={12} />
  return (
    <ul className="divide-tertiary border-secondary bg-primary divide-y overflow-hidden rounded-xl border">
      {versions.data.map((v) => (
        <li
          className="flex items-center gap-4 px-4 py-2.5 text-sm"
          key={v.version}
        >
          <span className="w-12 font-medium">v{v.version}</span>
          <span className="w-20">
            {v.version === activeVersion && (
              <StatusBadge status="success">Active</StatusBadge>
            )}
          </span>
          <span className="text-secondary flex-1">
            {plural(v.graph.nodes?.length ?? 0, {
              one: '# step',
              other: '# steps',
            })}
          </span>
          <UserIdentity
            displayNames={displayNames}
            email={v.created_by}
            size="small"
          />
          <span className="text-tertiary w-32 text-right text-xs">
            <RelativeTime value={v.created_at} />
          </span>
        </li>
      ))}
    </ul>
  )
}

import { useOrganization } from '@/contexts/OrganizationContext'
import { useAuth } from '@/hooks/useAuth'
import { hasPermission } from '@/hooks/useHasPermission'
import { useLogSources } from '@/hooks/useOrgResources'
import type { NavAccess } from '@/lib/nav'

/** What the current user has, for the gates of the nav registry. */
export function useNavAccess(): NavAccess {
  const { user } = useAuth()
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const can = (permission: string) => hasPermission(user, permission, orgSlug)
  const canReadLogs = can('logs:read')
  const { data: logSources, isError } = useLogSources(orgSlug ?? '', {
    enabled: canReadLogs,
  })
  return {
    can,
    // A disabled query keeps its cached data, so check the permission too.
    hasLogSources: canReadLogs && !!logSources?.length,
    isAdmin: user?.is_admin === true,
    logSourcesPending:
      canReadLogs && !!orgSlug && logSources === undefined && !isError,
  }
}

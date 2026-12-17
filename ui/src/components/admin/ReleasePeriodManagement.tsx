import { useNavigate, useParams, useSearchParams } from 'react-router-dom'

import { useQuery, useQueryClient } from '@tanstack/react-query'

import {
  listPendingApprovals,
  listReleaseApprovals,
  listReleasePeriods,
  type PendingReleaseApproval,
  type ReleasePeriod,
} from '@/api/releasePeriods'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useEnvironments } from '@/hooks/useOrgResources'
import { useUrlFlag } from '@/hooks/useUrlParam'
import { settingsPath } from '@/lib/nav'
import { queryKeys } from '@/lib/queryKeys'

import { ApprovalsTab } from './release-periods/ApprovalsTab'
import { PeriodsTab } from './release-periods/PeriodsTab'

/**
 * Sensitive release periods: the approval queue (default tab) and the
 * periods themselves. Deploys into a blocked environment need an admin
 * approval for the exact change.
 */
export function ReleasePeriodManagement() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''
  const timezone = selectedOrganization?.timezone ?? 'UTC'
  const navigate = useNavigate()
  const { slug } = useParams<{ slug?: string }>()
  const [params] = useSearchParams()
  const tab = slug === 'periods' ? 'periods' : 'approvals'
  const canWritePeriods = useHasPermission('release_period:write', orgSlug)
  const canApprove = useHasPermission('release_approval:write', orgSlug)
  const [includeUpcoming, setIncludeUpcoming] = useUrlFlag('upcoming')
  const queryClient = useQueryClient()
  const key = queryKeys.releasePeriods(orgSlug)

  const periods = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listReleasePeriods(orgSlug, signal),
    queryKey: [...key, 'periods'],
  })
  const pending = useQuery({
    enabled: !!orgSlug,
    // Keep rows across the upcoming toggle, never across organizations.
    placeholderData: (prev: PendingReleaseApproval[] | undefined, prevQuery) =>
      prevQuery?.queryKey[1] === orgSlug ? prev : undefined,
    queryFn: ({ signal }) =>
      listPendingApprovals(orgSlug, includeUpcoming, signal),
    queryKey: [...key, 'pending', includeUpcoming],
  })
  const approved = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listReleaseApprovals(orgSlug, signal),
    queryKey: [...key, 'approved'],
  })
  const environments = useEnvironments(orgSlug, {
    enabled: tab === 'periods',
  })
  const invalidate = () => queryClient.invalidateQueries({ queryKey: key })
  const counts = (period: ReleasePeriod) => ({
    approved: (approved.data ?? []).filter((a) =>
      a.period_ids.includes(period.id),
    ).length,
    pending: (pending.data ?? []).filter((r) =>
      r.periods.some((p) => p.slug === period.slug),
    ).length,
  })

  return (
    <div className="space-y-6">
      <p className="text-secondary">
        Deploys into blocked environments need an admin approval for the exact
        change.
      </p>
      <Tabs
        onValueChange={(value) =>
          navigate({
            pathname:
              value === 'periods'
                ? settingsPath('release-periods', 'periods')
                : settingsPath('release-periods'),
            search: includeUpcoming ? '?upcoming=1' : '',
          })
        }
        value={tab}
      >
        <TabsList className="mb-6">
          <TabsTrigger value="approvals">
            Pending approvals ({pending.data?.length ?? 0})
          </TabsTrigger>
          <TabsTrigger value="periods">Release periods</TabsTrigger>
        </TabsList>
        <TabsContent value="approvals">
          <ApprovalsTab
            approved={approved.data ?? []}
            canWrite={canApprove}
            counts={counts}
            error={periods.error ?? pending.error ?? approved.error}
            includeUpcoming={includeUpcoming}
            invalidate={invalidate}
            loading={periods.isLoading || pending.isLoading}
            onIncludeUpcoming={setIncludeUpcoming}
            orgSlug={orgSlug}
            pending={pending.data ?? []}
            periods={periods.data ?? []}
            projectId={params.get('project')}
            timezone={timezone}
          />
        </TabsContent>
        <TabsContent value="periods">
          <PeriodsTab
            canWrite={canWritePeriods}
            counts={counts}
            environments={environments.data ?? []}
            error={periods.error ?? environments.error}
            invalidate={invalidate}
            loading={periods.isLoading}
            orgSlug={orgSlug}
            periods={periods.data ?? []}
            timezone={timezone}
          />
        </TabsContent>
      </Tabs>
    </div>
  )
}

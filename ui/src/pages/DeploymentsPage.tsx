import { Navigate, useLocation, useParams } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'

import { getPullRequestCounts } from '@/api/pullRequestCounts'
import { DeliveryPipeline } from '@/components/deployments/DeliveryPipeline'
import { MergedNotDeployedReport } from '@/components/reports/MergedNotDeployedReport'
import { PageTabs, ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'

const TAB_IDS = ['waiting-to-ship', 'pipeline'] as const
// The URL params of the Pipeline filters. Old Pipeline links were
// /deployments with them; they open the Pipeline tab.
const PIPELINE_PARAMS = ['status', 'team', 'type']

/**
 * Work › Deployments: the merges waiting on a deploy (the default tab)
 * and the pipeline of every project that ships.
 */
export function DeploymentsPage() {
  const { tab = 'waiting-to-ship' } = useParams<{ tab?: string }>()
  const { search } = useLocation()
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const { data: counts } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => getPullRequestCounts(orgSlug, signal),
    queryKey: ['pullRequestCounts', orgSlug],
  })
  if (
    tab === 'waiting-to-ship' &&
    PIPELINE_PARAMS.some((k) => new URLSearchParams(search).has(k))
  ) {
    return (
      <Navigate replace to={{ pathname: '/deployments/pipeline', search }} />
    )
  }
  if (!(TAB_IDS as readonly string[]).includes(tab)) {
    return <Navigate replace to={{ pathname: '/deployments', search }} />
  }
  const unshipped = counts
    ? ` ${counts.projects.reduce((n, p) => n + p.unshipped, 0)}`
    : ''
  const tabs = [
    {
      id: 'waiting-to-ship',
      label: `Waiting to ship${unshipped}`,
      path: '/deployments',
    },
    { id: 'pipeline', label: 'Pipeline', path: '/deployments/pipeline' },
  ]
  return (
    <ZonePage>
      <PageTabs active={tab} tabs={tabs} />
      {tab === 'pipeline' && (
        <DeliveryPipeline counts={counts} orgSlug={orgSlug} />
      )}
      {tab === 'waiting-to-ship' && <MergedNotDeployedReport />}
    </ZonePage>
  )
}

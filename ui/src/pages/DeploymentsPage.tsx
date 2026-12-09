import { Navigate, useLocation, useParams } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'

import { getPullRequestCounts } from '@/api/pullRequestCounts'
import { DeliveryPipeline } from '@/components/deployments/DeliveryPipeline'
import { MergedNotDeployedReport } from '@/components/reports/MergedNotDeployedReport'
import { PageTabs, ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'

const TAB_IDS = ['pipeline', 'waiting-to-ship'] as const

/**
 * Work › Deployments: the pipeline of every project that ships and the
 * merges waiting on a deploy.
 */
export function DeploymentsPage() {
  const { tab = 'pipeline' } = useParams<{ tab?: string }>()
  const { search } = useLocation()
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const { data: counts } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => getPullRequestCounts(orgSlug, signal),
    queryKey: ['pullRequestCounts', orgSlug],
  })
  if (!(TAB_IDS as readonly string[]).includes(tab)) {
    return <Navigate replace to={{ pathname: '/deployments', search }} />
  }
  const unshipped = counts
    ? ` ${counts.projects.reduce((n, p) => n + p.unshipped, 0)}`
    : ''
  const tabs = [
    { id: 'pipeline', label: 'Pipeline', path: '/deployments' },
    {
      id: 'waiting-to-ship',
      label: `Waiting to ship${unshipped}`,
      path: '/deployments/waiting-to-ship',
    },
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

import { Navigate, useLocation, useParams } from 'react-router-dom'

import { PackageUsageReport } from '@/components/reports/PackageUsageReport'
import { ProblemPackagesReport } from '@/components/reports/ProblemPackagesReport'
import { PageTabs, ZonePage } from '@/components/ZonePage'

const TABS = [
  { id: 'usage', label: 'Usage', path: '/packages/usage' },
  {
    id: 'problem-packages',
    label: 'Problem packages',
    path: '/packages/problem-packages',
  },
]

/** Catalog › Packages: where a package runs, and the problem packages. */
export function PackagesPage() {
  const { tab } = useParams<{ tab?: string }>()
  const { search } = useLocation()
  const active = TABS.find((t) => t.id === tab)
  if (!active) {
    return <Navigate replace to={{ pathname: '/packages/usage', search }} />
  }
  return (
    <ZonePage>
      <PageTabs active={active.id} tabs={TABS} />
      {active.id === 'usage' ? (
        <PackageUsageReport />
      ) : (
        <ProblemPackagesReport />
      )}
    </ZonePage>
  )
}

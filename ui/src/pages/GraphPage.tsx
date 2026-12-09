import { Navigate, useParams } from 'react-router-dom'

import { GraphQueryManagement } from '@/components/admin/GraphQueryManagement'
import { ProjectsGraphReport } from '@/components/reports/ProjectsGraphReport'
import { PageTabs, ZonePage } from '@/components/ZonePage'
import { useAuth } from '@/hooks/useAuth'

const TABS = [
  { id: 'graph', label: 'Graph', path: '/graph' },
  { gate: { admin: true }, id: 'query', label: 'Query', path: '/graph/query' },
]

/** Catalog › Graph: the projects graph, and the Cypher query tool. */
export function GraphPage() {
  const { tab } = useParams<{ tab?: string }>()
  const isAdmin = useAuth().user?.is_admin === true
  if (tab && !(tab === 'query' && isAdmin)) {
    return <Navigate replace to="/graph" />
  }
  return (
    <ZonePage>
      <PageTabs active={tab ?? 'graph'} tabs={TABS} />
      {tab === 'query' ? <GraphQueryManagement /> : <ProjectsGraphReport />}
    </ZonePage>
  )
}

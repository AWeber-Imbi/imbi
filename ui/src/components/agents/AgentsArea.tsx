import { type ReactNode, useEffect } from 'react'

import { useLocation, useNavigate, useParams } from 'react-router-dom'

import { AgentRunners } from '@/components/admin/AgentRunners'
import { EgressDestinationManagement } from '@/components/admin/EgressDestinationManagement'
import { SecretsManagement } from '@/components/admin/secrets/SecretsManagement'
import { Breadcrumb } from '@/components/Breadcrumb'
import { SwarmSourcesPage } from '@/components/swarms/sources/SwarmSourcesPage'
import { SwarmsManagement } from '@/components/swarms/SwarmsManagement'
import { WorkflowsManagement } from '@/components/workflows/WorkflowsManagement'
import { PageTabs } from '@/components/ZonePage'

import { AgentsManagement } from './AgentsManagement'
import { agentsPath, type AgentsSection, useAgentsNav } from './agentsNav'
import { DashboardPage } from './DashboardPage'
import { PlatformPage } from './PlatformPage'

// The page of each section. The Record type makes a missing section a
// compile error.
const PAGES: Record<AgentsSection, ReactNode> = {
  dashboard: <DashboardPage />,
  egress: (
    <div className="p-8">
      <EgressDestinationManagement />
    </div>
  ),
  manage: <AgentsManagement />,
  platform: <PlatformPage />,
  runners: (
    <div className="p-8">
      <AgentRunners />
    </div>
  ),
  secrets: (
    <div className="p-8">
      <SecretsManagement />
    </div>
  ),
  'swarm-sources': <SwarmSourcesPage />,
  swarms: <SwarmsManagement />,
  workflows: <WorkflowsManagement />,
}

// Automate › Agents: two tabs of one page, each with its own URL.
const TABS = [
  { id: 'dashboard', label: 'Overview', path: agentsPath('dashboard') },
  { id: 'manage', label: 'Agents', path: agentsPath('manage') },
]

/**
 * The Agents area: the page for the section in the URL. The header menu
 * is the navigation between the sections.
 */
export function AgentsArea() {
  const { action, section, slug } = useParams<{
    action?: string
    section?: string
    slug?: string
  }>()
  const { search } = useLocation()
  const navigate = useNavigate()
  const items = useAgentsNav()
  // A page the user cannot open is the same as an unknown page.
  const visible = items.some((item) => item.id === section)
  const current: AgentsSection = visible
    ? (section as AgentsSection)
    : 'dashboard'

  useEffect(() => {
    if (section === 'usage') {
      // The Usage page moved to the reports. Old links open it there.
      navigate('/reports/agent-usage', { replace: true })
    } else if (section === 'ai-models') {
      // The AI Models page moved back to Admin. Old links open it there.
      const rest = [slug, action].filter((p): p is string => !!p)
      navigate(
        {
          pathname: ['/admin/ai-models', ...rest.map(encodeURIComponent)].join(
            '/',
          ),
          search,
        },
        { replace: true },
      )
    } else if (!visible) {
      navigate(agentsPath('dashboard'), { replace: true })
    }
  }, [action, section, slug, search, visible, navigate])

  if (slug || !TABS.some((t) => t.id === current)) return PAGES[current]
  return (
    <>
      <div className="px-8 pt-8">
        <Breadcrumb />
        <h1 className="mb-5 text-2xl font-semibold text-primary">Agents</h1>
        <PageTabs active={current} tabs={TABS} />
      </div>
      {PAGES[current]}
    </>
  )
}

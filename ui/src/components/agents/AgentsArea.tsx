import { type ReactNode, useEffect } from 'react'

import { useLocation, useNavigate, useParams } from 'react-router-dom'

import { AgentRunners } from '@/components/admin/AgentRunners'
import { EgressDestinationManagement } from '@/components/admin/EgressDestinationManagement'
import { SecretsManagement } from '@/components/admin/secrets/SecretsManagement'
import { SwarmSourcesPage } from '@/components/swarms/sources/SwarmSourcesPage'
import { SwarmsManagement } from '@/components/swarms/SwarmsManagement'
import { WorkflowsManagement } from '@/components/workflows/WorkflowsManagement'
import { usePageTitle } from '@/hooks/usePageTitle'
import { pageForPath, settingsPath } from '@/lib/nav'

import { AgentsManagement } from './AgentsManagement'
import { agentsPath, type AgentsSection, useAgentsNav } from './agentsNav'
import { PlatformPage } from './PlatformPage'

// The page of each section. The Record type makes a missing section a
// compile error.
const PAGES: Record<AgentsSection, ReactNode> = {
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

// The list pages of these sections are zone pages (ZonePage), which
// give their own shell and tab title.
const ZONED = new Set<AgentsSection>(['manage', 'swarms', 'workflows'])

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
  const current: AgentsSection = visible ? (section as AgentsSection) : 'manage'

  useEffect(() => {
    if (section === 'usage') {
      // The Usage page moved to the reports. Old links open it there.
      navigate('/reports/agent-usage', { replace: true })
    } else if (section === 'ai-models') {
      // The AI Models page moved to Settings. Old links open it there.
      const rest = [slug, action].filter((p): p is string => !!p)
      navigate(
        { pathname: settingsPath('ai-models', ...rest), search },
        { replace: true },
      )
    } else if (!visible) {
      navigate(agentsPath('manage'), { replace: true })
    }
  }, [action, section, slug, search, visible, navigate])

  if (!slug && ZONED.has(current)) return PAGES[current]
  return <AreaMain>{PAGES[current]}</AreaMain>
}

// The shell of a page that is not a zone page: a detail or an editor.
function AreaMain({ children }: { children: ReactNode }) {
  const { pathname } = useLocation()
  usePageTitle(pageForPath(pathname)?.label ?? 'Agents')
  return <main className="pt-(--app-top)">{children}</main>
}

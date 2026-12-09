import { type ReactNode, useEffect } from 'react'

import { useLocation, useNavigate, useParams } from 'react-router-dom'

import { SwarmsManagement } from '@/components/swarms/SwarmsManagement'
import { WorkflowsManagement } from '@/components/workflows/WorkflowsManagement'
import { usePageTitle } from '@/hooks/usePageTitle'
import { pageForPath } from '@/lib/nav'

import { AgentsManagement } from './AgentsManagement'
import { agentsPath, type AgentsSection, useAgentsNav } from './agentsNav'

// The page of each section that the area renders. REDIRECTS sends the
// agent platform setup sections to Settings before this area renders.
const PAGES = {
  manage: <AgentsManagement />,
  swarms: <SwarmsManagement />,
  workflows: <WorkflowsManagement />,
} satisfies Partial<Record<AgentsSection, ReactNode>>

type AreaSection = keyof typeof PAGES

/**
 * The Agents area: the page for the section in the URL. The header menu
 * is the navigation between the sections.
 */
export function AgentsArea() {
  const { section, slug } = useParams<{ section?: string; slug?: string }>()
  const navigate = useNavigate()
  const items = useAgentsNav()
  // A page the user cannot open is the same as an unknown page.
  const visible =
    !!section && section in PAGES && items.some((item) => item.id === section)
  const current: AreaSection = visible ? (section as AreaSection) : 'manage'

  useEffect(() => {
    if (!visible) navigate(agentsPath('manage'), { replace: true })
  }, [visible, navigate])

  // A list page is a zone page (ZonePage), with its own shell and title.
  if (!slug) return PAGES[current]
  return <AreaMain>{PAGES[current]}</AreaMain>
}

// The shell of a page that is not a zone page: a detail or an editor.
function AreaMain({ children }: { children: ReactNode }) {
  const { pathname } = useLocation()
  usePageTitle(pageForPath(pathname)?.label ?? 'Agents')
  return <main className="pt-(--app-top)">{children}</main>
}

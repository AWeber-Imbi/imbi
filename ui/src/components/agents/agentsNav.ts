import { createContext, useContext } from 'react'

import { Bot, Boxes, type LucideIcon, Workflow } from 'lucide-react'

import { useOrganization } from '@/contexts/OrganizationContext'
import { useAuth } from '@/hooks/useAuth'
import { hasPermission } from '@/hooks/useHasPermission'
import { settingsPath } from '@/lib/nav'

// The pages of the Agents area. The header menu and the area routing
// both use this list, so they always agree.

export interface AgentsNavItem {
  group: 'Agentic platform' | 'Settings'
  icon: LucideIcon
  id: AgentsSection
  label: string
  note: string
  /** An organization permission that also shows the page. */
  permission?: string
}

export type AgentsSection =
  | 'egress'
  | 'manage'
  | 'platform'
  | 'runners'
  | 'secrets'
  | 'swarm-sources'
  | 'swarms'
  | 'workflows'

export const AGENTS_BASE_PATH = '/agents'

const AGENTS_NAV: AgentsNavItem[] = [
  // The Settings pages are in alphabetical order.
  {
    group: 'Settings',
    icon: Bot,
    id: 'manage',
    label: 'Agents',
    note: 'Define and configure agents',
  },
  {
    group: 'Settings',
    icon: Boxes,
    id: 'swarms',
    label: 'Swarms',
    note: 'Changes that run across many projects',
    permission: 'swarm:read',
  },
  {
    group: 'Settings',
    icon: Workflow,
    id: 'workflows',
    label: 'Workflows',
    note: 'Multi-step runs that can invoke agents',
  },
]

export function agentsPath(section: AgentsSection, ...rest: string[]): string {
  // The agent platform setup pages are Settings pages.
  if (SETTINGS_IDS[section]) return settingsPath(SETTINGS_IDS[section], ...rest)
  return [
    `${AGENTS_BASE_PATH}/${section}`,
    ...rest.map(encodeURIComponent),
  ].join('/')
}

// The Settings page id of each agent platform setup section.
const SETTINGS_IDS: Partial<Record<AgentsSection, string>> = {
  egress: 'egress',
  platform: 'agent-platform',
  runners: 'runners',
  secrets: 'secrets',
  'swarm-sources': 'swarm-sources',
}

/**
 * The address of the ticket inbox, or of a ticket in it, as
 * {@link ticketsPath} takes its parts. An inbox shown inside another
 * page (a project's Tickets tab) keeps its tickets in that page.
 */
export type TicketHref = (...rest: string[]) => string

/** The tickets page (ADR 0028): `/tickets[/<org slug>/<short id>[/<tab>]]`. */
export function ticketsPath(...rest: string[]): string {
  return ['/tickets', ...rest.map(encodeURIComponent)].join('/')
}

const TicketHrefContext = createContext<TicketHref>(ticketsPath)

export const TicketHrefProvider = TicketHrefContext.Provider

/** The {@link AGENTS_NAV} pages that the current user can open. */
export function useAgentsNav(): AgentsNavItem[] {
  const { user } = useAuth()
  const { selectedOrganization } = useOrganization()
  const isAdmin = user?.is_admin === true
  return AGENTS_NAV.filter((item) => {
    if (!item.permission) return true
    // The API admits a platform administrator without membership.
    return (
      isAdmin ||
      hasPermission(user, item.permission, selectedOrganization?.slug)
    )
  })
}

/** The {@link TicketHref} of the inbox that shows the ticket. */
export function useTicketHref(): TicketHref {
  return useContext(TicketHrefContext)
}

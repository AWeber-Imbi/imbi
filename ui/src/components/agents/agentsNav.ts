import {
  Bot,
  Boxes,
  GitBranch,
  LockKeyhole,
  type LucideIcon,
  Server,
  SlidersHorizontal,
  Waypoints,
  Workflow,
} from 'lucide-react'

import { useOrganization } from '@/contexts/OrganizationContext'
import { useAuth } from '@/hooks/useAuth'
import { hasPermission } from '@/hooks/useHasPermission'
import { settingsPath } from '@/lib/nav'

// The pages of the Agents area. The header menu and the area routing
// both use this list, so they always agree.

export interface AgentsNavItem {
  /** Only platform administrators (`is_admin`) see the page. */
  adminOnly?: boolean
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
    adminOnly: true,
    group: 'Settings',
    icon: Waypoints,
    id: 'egress',
    label: 'Egress Destinations',
    note: 'Internal networks that runner pods may reach',
  },
  {
    group: 'Settings',
    icon: SlidersHorizontal,
    id: 'platform',
    label: 'Platform',
    note: 'Base configuration and plugin marketplaces',
  },
  {
    group: 'Settings',
    icon: Server,
    id: 'runners',
    label: 'Runners',
    note: 'Runner pools that serve the organization',
    permission: 'harness_pool:read',
  },
  {
    adminOnly: true,
    group: 'Settings',
    icon: LockKeyhole,
    id: 'secrets',
    label: 'Secrets',
    note: 'Secret providers, bindings, grants, and their audit',
  },
  {
    group: 'Settings',
    icon: GitBranch,
    id: 'swarm-sources',
    label: 'Swarm Sources',
    note: 'Git repositories that hold swarm definitions',
    permission: 'swarm:read',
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

/** The tickets page (ADR 0028): `/tickets[/<org slug>/<short id>[/<tab>]]`. */
export function ticketsPath(...rest: string[]): string {
  return ['/tickets', ...rest.map(encodeURIComponent)].join('/')
}

/** The {@link AGENTS_NAV} pages that the current user can open. */
export function useAgentsNav(): AgentsNavItem[] {
  const { user } = useAuth()
  const { selectedOrganization } = useOrganization()
  const isAdmin = user?.is_admin === true
  return AGENTS_NAV.filter((item) => {
    if (item.adminOnly) return isAdmin
    if (!item.permission) return true
    // The API admits a platform administrator without membership.
    return (
      isAdmin ||
      hasPermission(user, item.permission, selectedOrganization?.slug)
    )
  })
}

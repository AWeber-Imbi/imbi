import {
  Activity,
  BarChart3,
  Bot,
  Boxes,
  CalendarClock,
  FileText,
  FolderKanban,
  House,
  Inbox,
  type LucideIcon,
  MessageSquareText,
  Network,
  Package,
  Rocket,
  ScrollText,
  Workflow,
} from 'lucide-react'

// The one list of the places in Imbi: the zones of the top bar, their
// pages, the reports, and the Settings pages. The zone menus, the
// breadcrumb, the command palette and the Settings sidebar read it, so
// they always agree.
//
// A path is the route that opens the page today. When a page moves,
// change its path here and add the old one to REDIRECTS.

/** What the current user has, for {@link canSee}. */
export interface NavAccess {
  can: (permission: string) => boolean
  hasLogSources: boolean
  isAdmin: boolean
}

/** What a user must have to see an entry. No gate: every user. */
export interface NavGate {
  /** Platform administrators (`is_admin`) only. */
  admin?: boolean
  /** One of these organization permissions (or `is_admin`). */
  anyPermission?: string[]
  /** The organization has a log source that supports org-wide search. */
  logSources?: boolean
}

export interface NavPage {
  gate?: NavGate
  icon: LucideIcon
  id: string
  label: string
  /** Path prefixes that belong to the page. Default: `[path]`. */
  match?: string[]
  note: string
  path: string
  zone: ZoneId
}

export interface NavZone {
  icon: LucideIcon
  id: ZoneId
  label: string
  /** A zone with no menu is a link to its only page. */
  menu: boolean
}

export interface ReportEntry {
  gate?: NavGate
  /** The question group on the Reports page. */
  group: 'Delivery' | 'Quality' | 'Usage'
  id: string
  label: string
  path: string
}

export interface SettingsPage {
  gate?: NavGate
  /** The sidebar group. Personal pages have none. */
  group?: string
  id: string
  label: string
  path: string
  scope: SettingsScope
}

export type SettingsScope = 'organization' | 'personal' | 'platform'

export type ZoneId = 'automate' | 'catalog' | 'home' | 'reports' | 'work'

export const ZONES: NavZone[] = [
  { icon: House, id: 'home', label: 'Home', menu: false },
  { icon: FolderKanban, id: 'catalog', label: 'Catalog', menu: true },
  { icon: Inbox, id: 'work', label: 'Work', menu: true },
  { icon: Bot, id: 'automate', label: 'Automate', menu: true },
  { icon: BarChart3, id: 'reports', label: 'Reports', menu: false },
]

const ADMIN: NavGate = { admin: true }

export const PAGES: NavPage[] = [
  {
    icon: House,
    id: 'home',
    label: 'Home',
    match: ['/dashboard', '/tickets/waiting'],
    note: 'What waits on you, and the organization at a glance',
    path: '/dashboard',
    zone: 'home',
  },
  {
    icon: FolderKanban,
    id: 'projects',
    label: 'Projects',
    note: 'Every service, library and app',
    path: '/projects',
    zone: 'catalog',
  },
  {
    icon: Package,
    id: 'packages',
    label: 'Packages',
    note: 'Usage, status and advisories',
    path: '/packages',
    zone: 'catalog',
  },
  {
    icon: FileText,
    id: 'documents',
    label: 'Documents',
    note: 'Feed, index and reader',
    path: '/documents',
    zone: 'catalog',
  },
  {
    icon: Network,
    id: 'graph',
    label: 'Graph',
    note: 'Relationships across the organization',
    path: '/graph',
    zone: 'catalog',
  },
  {
    gate: { anyPermission: ['ticket:read'] },
    icon: Inbox,
    id: 'tickets',
    label: 'Tickets',
    note: 'The inbox of tickets',
    path: '/tickets',
    zone: 'work',
  },
  {
    icon: Rocket,
    id: 'deployments',
    label: 'Deployments',
    note: 'What is running, ready or waiting, by environment',
    path: '/deployments',
    zone: 'work',
  },
  {
    icon: Activity,
    id: 'activity',
    label: 'Activity',
    note: 'The operations log',
    path: '/activity',
    zone: 'work',
  },
  {
    gate: { anyPermission: ['logs:read'], logSources: true },
    icon: ScrollText,
    id: 'logs',
    label: 'Logs',
    note: 'Search the logs of every project',
    path: '/logs',
    zone: 'work',
  },
  {
    gate: { anyPermission: ['agent:read'] },
    icon: Bot,
    id: 'agents',
    label: 'Agents',
    match: ['/agents/dashboard', '/agents/manage'],
    note: 'Overview and agent definitions',
    path: '/agents/dashboard',
    zone: 'automate',
  },
  {
    gate: { anyPermission: ['swarm:read'] },
    icon: Boxes,
    id: 'swarm',
    label: 'Swarm',
    match: ['/agents/swarms'],
    note: 'One change across many projects',
    path: '/agents/swarms',
    zone: 'automate',
  },
  {
    gate: { anyPermission: ['agent:read'] },
    icon: Workflow,
    id: 'workflows',
    label: 'Workflows',
    match: ['/agents/workflows'],
    note: 'Multi-step runs that can invoke agents',
    path: '/agents/workflows',
    zone: 'automate',
  },
  {
    gate: { anyPermission: ['prompt:read'] },
    icon: MessageSquareText,
    id: 'prompts',
    label: 'Prompts',
    note: 'The prompts of the organization',
    path: '/prompts',
    zone: 'automate',
  },
  {
    gate: { anyPermission: ['scheduled_task:read'] },
    icon: CalendarClock,
    id: 'schedules',
    label: 'Schedules',
    note: 'Jobs that fire on a schedule',
    path: '/schedules',
    zone: 'automate',
  },
  {
    icon: BarChart3,
    id: 'reports',
    label: 'Reports',
    note: 'Quality, delivery and usage reports',
    path: '/reports',
    zone: 'reports',
  },
]

// The reports that stay in Reports. The others are pages of a zone.
export const REPORTS: ReportEntry[] = [
  report('Quality', 'monthly-improvement', 'Monthly Improvement'),
  report('Quality', 'score-history', 'Score History'),
  report('Quality', 'team-kpi', 'Team KPI'),
  report('Delivery', 'pr-activity', 'PR Activity'),
  report('Usage', 'agent-usage', 'Agent Usage'),
  report('Usage', 'document-readership', 'Document Readership'),
]

// Today's gates. Settings pages under /admin are for administrators
// only until the Settings area gates each page (plan slice E1).
export const SETTINGS_PAGES: SettingsPage[] = [
  personal('account', 'Account'),
  personal('connections', 'Connected accounts'),
  personal('api-keys', 'API keys'),
  personal('security', 'Security'),
  admin('organization', '', 'overview', 'Overview'),
  admin('organization', 'General', 'teams', 'Teams'),
  admin('organization', 'General', 'default-settings', 'Defaults'),
  admin('organization', 'General', 'tags', 'Tags'),
  admin('organization', 'Access', 'members', 'Members'),
  admin('organization', 'Access', 'service-accounts', 'Service accounts'),
  admin('organization', 'Delivery', 'environments', 'Environments'),
  admin('organization', 'Delivery', 'release-periods', 'Release periods'),
  admin('organization', 'Catalog model', 'project-types', 'Project types'),
  admin('organization', 'Catalog model', 'blueprints', 'Blueprints'),
  admin(
    'organization',
    'Catalog model',
    'link-definitions',
    'Link definitions',
  ),
  admin(
    'organization',
    'Catalog model',
    'scoring-policies',
    'Scoring policies',
  ),
  admin(
    'organization',
    'Catalog model',
    'document-templates',
    'Document templates',
  ),
  admin('organization', 'Connections', 'integrations', 'Integrations'),
  admin('organization', 'Connections', 'webhooks', 'Webhooks'),
  admin('organization', 'Connections', 'mcp-servers', 'MCP servers'),
  admin('organization', 'AI', 'ai-models', 'AI models'),
  admin('organization', 'AI', 'assistant', 'Assistant'),
  admin('organization', 'AI', 'slackbot', 'Slackbot'),
  {
    gate: { anyPermission: ['agent:read'] },
    group: 'Agent platform',
    id: 'agent-platform',
    label: 'Platform',
    path: '/agents/platform',
    scope: 'organization',
  },
  {
    gate: { anyPermission: ['harness_pool:read'] },
    group: 'Agent platform',
    id: 'runners',
    label: 'Runners',
    path: '/agents/runners',
    scope: 'organization',
  },
  {
    gate: { anyPermission: ['swarm:read'] },
    group: 'Agent platform',
    id: 'swarm-sources',
    label: 'Swarm sources',
    path: '/agents/swarm-sources',
    scope: 'organization',
  },
  admin('platform', 'Access', 'organizations', 'Organizations'),
  admin('platform', 'Access', 'users', 'Users'),
  admin('platform', 'Access', 'roles', 'Roles'),
  admin('platform', 'Access', 'oauth', 'Auth providers'),
  {
    gate: ADMIN,
    group: 'Agent platform',
    id: 'secrets',
    label: 'Secrets',
    path: '/agents/secrets',
    scope: 'platform',
  },
  {
    gate: ADMIN,
    group: 'Agent platform',
    id: 'egress',
    label: 'Egress destinations',
    path: '/agents/egress',
    scope: 'platform',
  },
  admin('platform', 'System', 'plugins', 'Plugins'),
  admin('platform', 'System', 'default-prompts', 'Default prompts'),
  admin('platform', 'System', 'maintenance', 'Maintenance'),
]

/** Old path prefix → new path prefix. Filled as pages move. */
export const REDIRECTS: [string, string][] = [
  ['/operations-log', '/activity'],
  ['/opslog', '/activity'],
  ['/reports/operations-log', '/activity'],
  ['/reports/projects-graph', '/graph'],
  ['/admin/graph-query', '/graph/query'],
  ['/reports/package-usage', '/packages/usage'],
  ['/reports/problem-packages', '/packages/problem-packages'],
  ['/admin/prompts', '/prompts'],
  ['/admin/scheduled-jobs', '/schedules'],
  ['/reports/merged-not-deployed', '/deployments/waiting-to-ship'],
  ['/reports/open-pull-requests', '/deployments/pull-requests'],
]

/** Whether a user with `access` sees an entry with `gate`. */
export function canSee(gate: NavGate | undefined, access: NavAccess): boolean {
  if (!gate) return true
  if (gate.admin && !access.isAdmin) return false
  if (gate.logSources && !access.hasLogSources) return false
  if (gate.anyPermission) {
    return access.isAdmin || gate.anyPermission.some((p) => access.can(p))
  }
  return true
}

/**
 * The page that owns `pathname`: the page with the longest matching
 * path prefix. Undefined for a path in no zone (Settings, profiles).
 */
export function pageForPath(pathname: string): NavPage | undefined {
  let best: NavPage | undefined
  let bestLength = 0
  for (const page of PAGES) {
    for (const prefix of page.match ?? [page.path]) {
      if (prefix.length > bestLength && startsWithSegment(pathname, prefix)) {
        best = page
        bestLength = prefix.length
      }
    }
  }
  return best
}

/** `pathname` with each `REDIRECTS` prefix replaced; null if none applies. */
export function redirectFor(pathname: string): null | string {
  for (const [from, to] of REDIRECTS) {
    if (startsWithSegment(pathname, from)) {
      return to + pathname.slice(from.length)
    }
  }
  return null
}

function admin(
  scope: SettingsScope,
  group: string,
  id: string,
  label: string,
): SettingsPage {
  return { gate: ADMIN, group, id, label, path: `/admin/${id}`, scope }
}

function personal(id: string, label: string): SettingsPage {
  return { id, label, path: `/settings/${id}`, scope: 'personal' }
}

function report(
  group: ReportEntry['group'],
  id: string,
  label: string,
): ReportEntry {
  return { group, id, label, path: `/reports/${id}` }
}

function startsWithSegment(pathname: string, prefix: string): boolean {
  return (
    pathname === prefix ||
    pathname.startsWith(prefix.endsWith('/') ? prefix : `${prefix}/`)
  )
}

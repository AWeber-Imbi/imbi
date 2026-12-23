import {
  Activity,
  BarChart3,
  Bot,
  Boxes,
  Bug,
  CalendarClock,
  FileText,
  FolderKanban,
  Gauge,
  GitPullRequest,
  House,
  Inbox,
  type LucideIcon,
  MessageSquareText,
  Network,
  Package,
  Rocket,
  ScrollText,
  Server,
  Target,
  Users,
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
  /** The log sources are still loading: `hasLogSources` is not final. */
  logSourcesPending?: boolean
}

/** What a user must have to see an entry. No gate: every user. */
export interface NavGate {
  /** Platform administrators (`is_admin`) only. */
  admin?: boolean
  /** All of these organization permissions (or `is_admin`). */
  allPermissions?: string[]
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
  /**
   * A page that is coming: the zone menu shows it disabled, with a Soon
   * badge. It has no route; nothing else lists it.
   */
  soon?: true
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
  /** The question group of the report; it picks the menu icon. */
  group: 'Delivery' | 'Platform' | 'Quality' | 'Usage'
  id: string
  label: string
  /** The line under the title of the report. */
  note: string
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

type SettingsScope = 'organization' | 'personal' | 'platform'

type ZoneId = 'automate' | 'catalog' | 'home' | 'reports' | 'work'

// Home first, then A-Z.
export const ZONES: NavZone[] = [
  { icon: House, id: 'home', label: 'Home', menu: false },
  { icon: Bot, id: 'automate', label: 'Automate', menu: true },
  { icon: FolderKanban, id: 'catalog', label: 'Catalog', menu: true },
  { icon: BarChart3, id: 'reports', label: 'Reports', menu: true },
  { icon: Inbox, id: 'work', label: 'Work', menu: true },
]

const ADMIN: NavGate = { admin: true }

// The reports that stay in Reports. The others are pages of a zone.
export const REPORTS: ReportEntry[] = [
  report(
    'Quality',
    'monthly-improvement',
    'Monthly Improvement',
    'Score improvement by team for a selected month',
  ),
  report(
    'Quality',
    'score-history',
    'Score History',
    'Avg score trend per team over time',
  ),
  report('Quality', 'team-kpi', 'Team KPI', 'Quality score rollup by team'),
  report(
    'Delivery',
    'operations-log',
    'Operations Log',
    'Operational events across the org',
  ),
  report(
    'Delivery',
    'pr-activity',
    'PR Activity',
    'PRs created, open, closed, and merged per team member, since a chosen date',
  ),
  report(
    'Usage',
    'agent-usage',
    'Agent Usage',
    'Token use and cost of the agents, by day and by agent',
  ),
  report(
    'Usage',
    'document-readership',
    'Document Readership',
    'Most-read, stale, and never-read documents across the org',
  ),
  report(
    'Platform',
    'system-health',
    'System Health',
    'The state of the datastores and services of this Imbi',
    ADMIN,
  ),
]

const REPORT_ICONS: Record<ReportEntry['group'], LucideIcon> = {
  Delivery: Rocket,
  Platform: Server,
  Quality: Gauge,
  Usage: Activity,
}

const ALL_PAGES: NavPage[] = [
  {
    icon: House,
    id: 'home',
    label: 'Home',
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
    gate: { anyPermission: ['team:read'] },
    icon: Users,
    id: 'teams',
    label: 'Teams',
    note: 'Who owns what, and how it is doing',
    path: '/teams',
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
    gate: { anyPermission: ['initiative:read'] },
    icon: Target,
    id: 'initiatives',
    label: 'Initiatives',
    note: 'The bodies of work that tickets belong to',
    path: '/initiatives',
    zone: 'work',
  },
  {
    icon: Rocket,
    id: 'deployments',
    label: 'Deployments',
    note: 'Merges waiting to ship, and the delivery pipeline',
    path: '/deployments',
    zone: 'work',
  },
  {
    icon: GitPullRequest,
    id: 'pull-requests',
    label: 'Pull requests',
    note: 'Open pull requests across every project',
    path: '/pull-requests',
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
    gate: { allPermissions: ['error:read', 'project:read'] },
    icon: Bug,
    id: 'errors',
    label: 'Errors',
    note: 'The errors of every project',
    path: '/errors',
    zone: 'work',
  },
  {
    gate: { anyPermission: ['agent:read'] },
    icon: Bot,
    id: 'agents',
    label: 'Agents',
    match: ['/agents/manage'],
    note: 'Define and configure agents',
    path: '/agents/manage',
    zone: 'automate',
  },
  {
    gate: { anyPermission: ['swarm:read'] },
    icon: Boxes,
    id: 'swarm',
    label: 'Swarms',
    match: ['/agents/swarms'],
    note: 'One change across many projects',
    path: '/agents/swarms',
    zone: 'automate',
  },
  {
    gate: { anyPermission: ['workflow:read'] },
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
  // Each report is a page of the Reports zone.
  ...REPORTS.map(
    (r): NavPage => ({
      gate: r.gate,
      icon: REPORT_ICONS[r.group],
      id: `report-${r.id}`,
      label: r.label,
      note: r.note,
      path: r.path,
      zone: 'reports',
    }),
  ),
]

/** The pages that open. Only the zone menu reads {@link SOON_PAGES}. */
export const PAGES = ALL_PAGES.filter((p) => !p.soon)

/** The pages that are coming; see `NavPage.soon`. */
export const SOON_PAGES = ALL_PAGES.filter((p) => p.soon)

// Today's gates. Settings pages under /admin are for administrators
// only until the Settings area gates each page (plan slice E1).
export const SETTINGS_PAGES: SettingsPage[] = [
  personal('account', 'Account'),
  personal('appearance', 'Appearance'),
  personal('availability', 'Availability'),
  personal('shortcuts', 'Shortcuts'),
  personal('connections', 'Connected accounts'),
  personal('api-keys', 'API keys'),
  personal('security', 'Security'),
  org('General', 'teams', 'Teams', 'team:read'),
  // Defaults edits the organization; its permission is unverified.
  org('General', 'default-settings', 'Defaults'),
  org('General', 'tags', 'Tags', 'tag:read'),
  org('Access', 'members', 'Members', 'organization:members:manage'),
  org('Access', 'service-accounts', 'Service accounts', 'service_account:read'),
  org('Delivery', 'environments', 'Environments', 'environment:read'),
  org('Delivery', 'order-of-work', 'Order of work', 'initiative:read'),
  org('Delivery', 'release-periods', 'Release periods', 'release_period:read'),
  org('Catalog model', 'project-types', 'Project types', 'project_type:read'),
  org('Catalog model', 'blueprints', 'Blueprints', 'blueprint:read'),
  org(
    'Catalog model',
    'link-definitions',
    'Link definitions',
    'link_definition:read',
  ),
  org(
    'Catalog model',
    'scoring-policies',
    'Scoring policies',
    'scoring_policy:read',
  ),
  org(
    'Catalog model',
    'document-templates',
    'Document templates',
    'document_template:read',
  ),
  org('Connections', 'integrations', 'Integrations', 'integration:read'),
  org('Connections', 'webhooks', 'Webhooks', 'webhook:read'),
  org('Connections', 'mcp-servers', 'MCP servers', 'mcp_server:read'),
  org('AI', 'ai-models', 'AI models', 'ai_model:read'),
  org('AI', 'assistant', 'Assistant', 'prompt:read'),
  org('AI', 'slackbot', 'Slackbot', 'prompt:read'),
  org('AI', 'memory', 'Memory', 'memory:read'),
  org('Agent platform', 'agent-platform', 'Platform', 'agent:read'),
  org('Agent platform', 'runners', 'Runners', 'harness_pool:read'),
  org('Agent platform', 'swarm-sources', 'Swarm sources', 'swarm:read'),
  org('Agent platform', 'secrets', 'Secrets'),
  org(
    'Agent platform',
    'egress',
    'Egress destinations',
    'egress_destination:read',
  ),
  platform('Access', 'organizations', 'Organizations'),
  platform('Access', 'users', 'Users'),
  platform('Access', 'roles', 'Roles'),
  platform('Access', 'oauth', 'Auth providers'),
  platform('System', 'plugins', 'Plugins'),
  platform('System', 'default-prompts', 'Default prompts'),
  platform('System', 'maintenance', 'Maintenance'),
]

/** Old path prefix → new path prefix. Filled as pages move. */
export const REDIRECTS: [string, string][] = [
  ['/operations-log', '/reports/operations-log'],
  ['/opslog', '/reports/operations-log'],
  ['/activity', '/reports/operations-log'],
  ['/reports/projects-graph', '/graph'],
  ['/admin/graph-query', '/graph/query'],
  ['/reports/package-usage', '/packages/usage'],
  ['/reports/problem-packages', '/packages/problem-packages'],
  ['/admin/prompts', '/prompts'],
  ['/admin/scheduled-jobs', '/schedules'],
  ['/reports/merged-not-deployed', '/deployments'],
  // Waiting to ship is the default tab of Deployments.
  ['/deployments/waiting-to-ship', '/deployments'],
  // The Settings Overview is the System Health report now.
  ['/settings/organization/overview', '/reports/system-health'],
  ['/admin/overview', '/reports/system-health'],
  ['/reports/open-pull-requests', '/pull-requests'],
  ['/deployments/pull-requests', '/pull-requests'],
  // The Admin area, the Agents setup pages and the user settings tabs
  // are one Settings area now.
  ...SETTINGS_PAGES.filter((p) => p.scope !== 'personal').map(
    (p): [string, string] => [`/admin/${p.id}`, p.path],
  ),
  ['/admin/agent-runners', '/settings/organization/runners'],
  ['/admin/egress-destinations', '/settings/organization/egress'],
  ['/agents/platform', '/settings/organization/agent-platform'],
  ['/agents/runners', '/settings/organization/runners'],
  ['/agents/swarm-sources', '/settings/organization/swarm-sources'],
  ['/agents/secrets', '/settings/organization/secrets'],
  ['/agents/egress', '/settings/organization/egress'],
  ['/settings/platform/secrets', '/settings/organization/secrets'],
  ['/settings/platform/egress', '/settings/organization/egress'],
  ['/agents/ai-models', '/settings/organization/ai-models'],
  ['/agents/usage', '/reports/agent-usage'],
  // Agents has no Overview tab: the agents list is the page.
  ['/agents/dashboard', '/agents/manage'],
  ...SETTINGS_PAGES.filter((p) => p.scope === 'personal').map(
    (p): [string, string] => [`/settings/${p.id}`, p.path],
  ),
  // Waiting on me is the To do tab of Home.
  ['/tickets/waiting', '/dashboard/todo'],
  // Last: any other /admin URL opens Settings.
  ['/admin', '/settings'],
]

/** Whether a user with `access` sees an entry with `gate`. */
export function canSee(gate: NavGate | undefined, access: NavAccess): boolean {
  if (!gate) return true
  if (gate.admin && !access.isAdmin) return false
  if (gate.logSources && !access.hasLogSources) return false
  if (gate.allPermissions && !access.isAdmin) {
    return gate.allPermissions.every((p) => access.can(p))
  }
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

/**
 * The path of the Settings page `id`, with `rest` (encoded) after it.
 * Throws for an unknown id, so a renamed page fails in tests, not in a
 * dead link.
 */
export function settingsPath(id: string, ...rest: string[]): string {
  const page = SETTINGS_PAGES.find((p) => p.id === id)
  if (!page) throw new Error(`No Settings page ${id}`)
  return [page.path, ...rest.map(encodeURIComponent)].join('/')
}

/** An organization page, gated by the permission its list route needs. */
function org(
  group: string,
  id: string,
  label: string,
  permission?: string,
): SettingsPage {
  return {
    gate: permission ? { anyPermission: [permission] } : ADMIN,
    group,
    id,
    label,
    path: `/settings/organization/${id}`,
    scope: 'organization',
  }
}

function personal(id: string, label: string): SettingsPage {
  return { id, label, path: `/settings/personal/${id}`, scope: 'personal' }
}

/** A platform page: administrators only. */
function platform(group: string, id: string, label: string): SettingsPage {
  return {
    gate: ADMIN,
    group,
    id,
    label,
    path: `/settings/platform/${id}`,
    scope: 'platform',
  }
}

function report(
  group: ReportEntry['group'],
  id: string,
  label: string,
  note: string,
  gate?: NavGate,
): ReportEntry {
  return { gate, group, id, label, note, path: `/reports/${id}` }
}

function startsWithSegment(pathname: string, prefix: string): boolean {
  return (
    pathname === prefix ||
    pathname.startsWith(prefix.endsWith('/') ? prefix : `${prefix}/`)
  )
}

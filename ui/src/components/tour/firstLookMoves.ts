import { type NavGate, pageForPath, REPORTS, SETTINGS_PAGES } from '@/lib/nav'

/** One move of the new layout: an old place and where it lives now. */
export interface Move {
  from: string
  /** The new path; a target of a `REDIRECTS` entry. */
  path: string
  to: string
}

/** The moves of one zone, for one step of the tour. */
export interface MoveGroup {
  /** The `data-tour` anchor of the place where the moves now live. */
  anchor: string
  id: string
  moves: Move[]
  title: string
}

// The big moves of `REDIRECTS`, by the zone they moved to, in the
// top bar's order (left to right), Settings last. The tests
// check that each path is a REDIRECTS target, so a page that moves
// again fails there.
export const MOVE_GROUPS: MoveGroup[] = [
  {
    anchor: 'zone-automate',
    id: 'moved-automate',
    moves: [
      { from: 'Admin › Prompts', path: '/prompts', to: 'Automate › Prompts' },
      {
        from: 'Admin › Scheduled Jobs',
        path: '/schedules',
        to: 'Automate › Schedules',
      },
    ],
    title: 'Moved to Automate',
  },
  {
    anchor: 'zone-catalog',
    id: 'moved-catalog',
    moves: [
      {
        from: 'Reports › Projects Graph and Admin › Graph Query',
        path: '/graph',
        to: 'Catalog › Graph',
      },
      {
        from: 'Reports › Package Usage and Problem Packages',
        path: '/packages/usage',
        to: 'Catalog › Packages',
      },
    ],
    title: 'Moved to Catalog',
  },
  {
    anchor: 'zone-reports',
    id: 'moved-reports',
    moves: [
      {
        from: 'Activity and the Operations Log',
        path: '/reports/operations-log',
        to: 'Reports › Operations Log',
      },
      {
        from: 'Settings › Overview',
        path: '/reports/system-health',
        to: 'Reports › System Health',
      },
    ],
    title: 'Moved to Reports',
  },
  {
    anchor: 'zone-work',
    id: 'moved-work',
    moves: [
      {
        from: 'Reports › Merged, Not Deployed',
        path: '/deployments',
        to: 'Work › Deployments › Waiting to ship',
      },
      {
        from: 'Reports › Open Pull Requests',
        path: '/pull-requests',
        to: 'Work › Pull requests',
      },
    ],
    title: 'Moved to Work',
  },
  {
    anchor: 'settings',
    id: 'moved-settings',
    moves: [
      {
        from: 'The Admin area and your user settings',
        path: '/settings',
        to: 'Settings',
      },
      {
        from: 'Agent secrets and egress destinations',
        path: '/settings/organization/secrets',
        to: 'Settings › Organization › Agent platform',
      },
    ],
    title: 'Moved to Settings',
  },
]

/** The gate of the page at `path`: a zone page, a report or a Settings page. */
export function gateFor(path: string): NavGate | undefined {
  const report = REPORTS.find((r) => r.path === path)
  if (report) return report.gate
  const setting = SETTINGS_PAGES.find((p) => p.path === path)
  if (setting) return setting.gate
  return pageForPath(path)?.gate
}

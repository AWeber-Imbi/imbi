import { describe, expect, it } from 'vitest'

import {
  canSee,
  type NavAccess,
  pageForPath,
  PAGES,
  redirectFor,
  REDIRECTS,
  REPORTS,
  SETTINGS_PAGES,
  settingsPath,
  SOON_PAGES,
  ZONES,
} from '../nav'

function access(permissions: string[], isAdmin = false): NavAccess {
  return {
    can: (p) => permissions.includes(p),
    hasLogSources: true,
    isAdmin,
  }
}

describe('nav registry', () => {
  it('has unique ids and paths', () => {
    for (const list of [PAGES, REPORTS, SETTINGS_PAGES]) {
      const ids = list.map((e) => e.id)
      expect(new Set(ids).size).toBe(ids.length)
      const paths = list.map((e) => e.path)
      expect(new Set(paths).size).toBe(paths.length)
    }
  })

  it('puts every page in a zone, at most five per zone', () => {
    for (const zone of ZONES) {
      const pages = PAGES.filter((p) => p.zone === zone.id)
      expect(pages.length).toBeGreaterThan(0)
      // Reports lists every report; the other menus stay short.
      if (zone.id === 'reports') expect(pages).toHaveLength(REPORTS.length)
      else expect(pages.length).toBeLessThanOrEqual(5)
      if (!zone.menu) expect(pages).toHaveLength(1)
    }
  })

  it('finds the page of a path by its longest prefix', () => {
    expect(pageForPath('/reports/team-kpi')?.id).toBe('report-team-kpi')
    expect(pageForPath('/dashboard/todo')?.id).toBe('home')
    expect(pageForPath('/tickets/acme/T-1')?.id).toBe('tickets')
    expect(pageForPath('/projects/abc/overview')?.id).toBe('projects')
    expect(pageForPath('/agents/swarms/x')?.id).toBe('swarm')
    expect(pageForPath('/teams/pse/members')?.id).toBe('teams')
    expect(pageForPath('/projectsx')).toBeUndefined()
    expect(pageForPath('/settings/account')).toBeUndefined()
  })

  it('keeps a coming page out of PAGES, paths and redirects', () => {
    expect(SOON_PAGES.map((p) => [p.id, p.zone])).toContainEqual([
      'errors',
      'work',
    ])
    expect(PAGES.some((p) => p.soon)).toBe(false)
    expect(pageForPath('/errors')).toBeUndefined()
    expect(REDIRECTS.some(([, to]) => to === '/errors')).toBe(false)
  })

  it('lists Pull requests in Work right after Deployments', () => {
    const work = PAGES.filter((p) => p.zone === 'work').map((p) => p.id)
    expect(work.indexOf('pull-requests')).toBe(work.indexOf('deployments') + 1)
    expect(pageForPath('/pull-requests')?.path).toBe('/pull-requests')
  })
})

describe('REDIRECTS', () => {
  it('sends every old prefix to a page path or a child of one', () => {
    for (const [, to] of REDIRECTS) {
      if (to === '/settings') continue
      const setting = SETTINGS_PAGES.find((p) => p.path === to)
      if (setting) continue
      const page = pageForPath(to)
      expect(page, to).toBeDefined()
      expect(to.startsWith(page?.path ?? '?'), to).toBe(true)
    }
  })

  it('keeps no old prefix that a page still claims', () => {
    for (const [from] of REDIRECTS) {
      const page = pageForPath(from)
      expect(page?.match ?? [], from).not.toContain(from)
      expect(page?.path, from).not.toBe(from)
    }
  })

  it.each([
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
    ['/deployments/waiting-to-ship', '/deployments'],
    ['/reports/open-pull-requests', '/pull-requests'],
    ['/deployments/pull-requests', '/pull-requests'],
    ['/admin/teams', '/settings/organization/teams'],
    ['/admin/users', '/settings/platform/users'],
    ['/admin/agent-runners', '/settings/organization/runners'],
    ['/agents/runners', '/settings/organization/runners'],
    ['/agents/secrets', '/settings/organization/secrets'],
    ['/settings/api-keys', '/settings/personal/api-keys'],
    ['/tickets/waiting', '/dashboard/todo'],
    ['/settings/organization/overview', '/reports/system-health'],
    ['/admin/overview', '/reports/system-health'],
    ['/admin', '/settings'],
  ])('maps %s to %s', (from, to) => {
    expect(redirectFor(from)).toBe(to)
  })

  it('keeps the rest of the path', () => {
    expect(redirectFor('/opslog/x')).toBe('/reports/operations-log/x')
    expect(redirectFor('/admin/scheduled-jobs/acme%3Ajob/edit')).toBe(
      '/schedules/acme%3Ajob/edit',
    )
    expect(redirectFor('/admin/teams/core/edit')).toBe(
      '/settings/organization/teams/core/edit',
    )
    expect(redirectFor('/settings/personal/account')).toBeNull()
    expect(redirectFor('/reports/team-kpi')).toBeNull()
    expect(redirectFor('/opslogs')).toBeNull()
  })
})

describe('settingsPath', () => {
  it('gives the path of a Settings page and encodes the rest', () => {
    expect(settingsPath('teams', 'a b')).toBe(
      '/settings/organization/teams/a%20b',
    )
    expect(() => settingsPath('nope')).toThrow()
  })
})

describe('canSee', () => {
  it('admits everyone with no gate', () => {
    expect(canSee(undefined, access([]))).toBe(true)
  })

  it('admits admins only to admin pages', () => {
    expect(canSee({ admin: true }, access(['ticket:read']))).toBe(false)
    expect(canSee({ admin: true }, access([], true))).toBe(true)
  })

  it('admits any of the permissions, or an admin', () => {
    const gate = { anyPermission: ['agent:read', 'swarm:read'] }
    expect(canSee(gate, access(['swarm:read']))).toBe(true)
    expect(canSee(gate, access(['ticket:read']))).toBe(false)
    expect(canSee(gate, access([], true))).toBe(true)
  })

  it('needs a log source for Logs', () => {
    const logs = PAGES.find((p) => p.id === 'logs')
    const noSources = { ...access(['logs:read']), hasLogSources: false }
    expect(canSee(logs?.gate, access(['logs:read']))).toBe(true)
    expect(canSee(logs?.gate, noSources)).toBe(false)
  })
})

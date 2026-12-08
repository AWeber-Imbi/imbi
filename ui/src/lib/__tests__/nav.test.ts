import { describe, expect, it } from 'vitest'

import {
  canSee,
  type NavAccess,
  pageForPath,
  PAGES,
  REPORTS,
  SETTINGS_PAGES,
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
      expect(pages.length).toBeLessThanOrEqual(5)
      if (!zone.menu) expect(pages).toHaveLength(1)
    }
  })

  it('finds the page of a path by its longest prefix', () => {
    expect(pageForPath('/reports')?.id).toBe('reports')
    expect(pageForPath('/reports/operations-log')?.id).toBe('activity')
    expect(pageForPath('/reports/team-kpi')?.id).toBe('reports')
    expect(pageForPath('/tickets/waiting')?.id).toBe('home')
    expect(pageForPath('/tickets/acme/T-1')?.id).toBe('tickets')
    expect(pageForPath('/projects/abc/overview')?.id).toBe('projects')
    expect(pageForPath('/agents/swarms/x')?.id).toBe('swarm')
    expect(pageForPath('/projectsx')).toBeUndefined()
    expect(pageForPath('/settings/account')).toBeUndefined()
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

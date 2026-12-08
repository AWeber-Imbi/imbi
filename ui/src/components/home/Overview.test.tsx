import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { render, screen } from '@/test/utils'
import type { DashboardMetrics } from '@/types'

import { Overview } from './Overview'

// Every endpoint waits forever unless a test gives it data.
// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (original) => {
  const actual = await original<Record<string, unknown>>()
  return Object.fromEntries(
    Object.entries(actual).map(([k, v]) => [
      k,
      typeof v === 'function' ? vi.fn(() => new Promise(() => {})) : v,
    ]),
  )
})

const auth = vi.hoisted(() => ({
  user: null as null | Record<string, unknown>,
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => auth }))

const series = (total: number) => ({ daily: [total, 0, 0, 0, 0, 0, 0], total })

const METRICS = {
  deployments: series(9),
  deployments_by_environment: [],
  events: series(12),
  ops_log: series(40),
  pull_requests: series(7),
  releases: series(3),
  since: '2026-12-01T00:00:00Z',
} as unknown as DashboardMetrics

function member(isAdmin: boolean, permissions: string[]) {
  auth.user = {
    email: 'me@x.com',
    is_admin: isAdmin,
    organizations: [{ organization_slug: 'acme', permissions }],
    permissions: [],
  }
}

describe('Home Overview', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.getDashboardMetrics).mockResolvedValue(METRICS)
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      { score: 90 },
      { score: 80 },
      { score: 40 },
      { score: null },
    ] as unknown as Awaited<ReturnType<typeof endpoints.getProjectsSlim>>)
  })

  it('shows the activity tiles, project health and resources to an admin', async () => {
    member(true, [])
    render(<Overview orgSlug="acme" />)
    const catalog = await screen.findByRole('region', {
      name: 'Catalog activity',
    })
    expect(catalog).toHaveTextContent('Ops log entries40')
    expect(catalog).toHaveTextContent('New versions3')
    expect(catalog).toHaveTextContent('Pull requests7')
    const health = await screen.findByRole('region', {
      name: 'Project health',
    })
    // (90 + 80 + 40) / 3, rounded; the unscored project is left out.
    expect(health).toHaveTextContent('3 projects · average 70')
    expect(screen.getByRole('region', { name: 'Resources' })).toHaveTextContent(
      'claude mcp add imbi',
    )
  })

  it('shows project health but no activity tiles to a project reader', async () => {
    member(false, ['project:read'])
    render(<Overview orgSlug="acme" />)
    expect(
      await screen.findByRole('region', { name: 'Project health' }),
    ).toBeInTheDocument()
    expect(endpoints.getDashboardMetrics).not.toHaveBeenCalled()
    expect(
      screen.queryByRole('region', { name: 'Catalog activity' }),
    ).not.toBeInTheDocument()
  })
})

import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { getPullRequestCounts } from '@/api/pullRequestCounts'
import { render, screen, within } from '@/test/utils'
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

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/pullRequestCounts', async () => {
  // The hook calls the fetcher inside its own module, so mock both: the
  // hook reads the cache through the mocked fetcher.
  const { useQuery } = await import('@tanstack/react-query')
  const getPullRequestCounts = vi.fn(() => new Promise(() => {}))
  return {
    getPullRequestCounts,
    usePullRequestCounts: (orgSlug: string, enabled = true) =>
      useQuery({
        enabled,
        queryFn: () => getPullRequestCounts(),
        queryKey: ['pullRequestCounts', orgSlug],
      }),
  }
})

const auth = vi.hoisted(() => ({
  user: null as null | Record<string, unknown>,
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => auth }))

const series = (total: number) => ({ daily: [total, 0, 0, 0, 0, 0, 0], total })

const METRICS = {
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

  it('shows the activity tiles, project health and resources to a reader', async () => {
    member(false, ['project:read', 'operations_log:read'])
    render(<Overview orgSlug="acme" />)
    const catalog = await screen.findByRole('region', {
      name: 'Catalog activity',
    })
    // Short labels; the full names are the accessible names.
    expect(
      await within(catalog).findByRole('group', {
        name: 'Ops log entries: 40',
      }),
    ).toHaveTextContent('Ops log40')
    for (const name of ['New versions: 3', 'PRs opened: 7'])
      expect(within(catalog).getByRole('group', { name })).toBeInTheDocument()
    // (90 + 80 + 40) / 3, rounded; the unscored project is left out.
    expect(
      await screen.findByText('3 projects · average 70'),
    ).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Resources' })).toHaveTextContent(
      'claude mcp add --transport http imbi',
    )
  })

  it('shows no activity tiles to a member who cannot read the ops log', async () => {
    member(false, ['ticket:read', 'project:read'])
    render(<Overview orgSlug="acme" />)
    expect(
      await screen.findByRole('region', { name: 'Agents' }),
    ).toBeInTheDocument()
    expect(endpoints.getDashboardMetrics).not.toHaveBeenCalled()
    expect(
      screen.queryByRole('region', { name: 'Catalog activity' }),
    ).not.toBeInTheDocument()
  })

  it('sums up team health for a project reader', async () => {
    member(false, ['project:read'])
    vi.mocked(endpoints.getScoreRollup).mockResolvedValue([
      { avg_score: 80, key: 'qa', last_updated: null },
      { avg_score: 60, key: 'ops', last_updated: null },
    ] as unknown as Awaited<ReturnType<typeof endpoints.getScoreRollup>>)
    vi.mocked(endpoints.getMonthlyImprovement).mockResolvedValue([
      { current_avg_score: 80, key: 'qa', previous_avg_score: 75 },
      { current_avg_score: 60, key: 'ops', previous_avg_score: 70 },
    ] as unknown as Awaited<ReturnType<typeof endpoints.getMonthlyImprovement>>)
    vi.mocked(endpoints.listTeams).mockResolvedValue([
      { name: 'QA', slug: 'qa' },
      { name: 'Ops', slug: 'ops' },
    ] as unknown as Awaited<ReturnType<typeof endpoints.listTeams>>)
    // The summary waits for every figure the user can read.
    vi.mocked(endpoints.getOrgPendingDeployPullRequests).mockResolvedValue({
      data: [],
      total: 0,
    } as unknown as Awaited<
      ReturnType<typeof endpoints.getOrgPendingDeployPullRequests>
    >)
    render(<Overview orgSlug="acme" />)
    expect(await screen.findByText(/fell 10 points for Ops/)).toHaveTextContent(
      /rose 5 for QA/,
    )
  })

  it('links the waiting count to the tickets that need input', async () => {
    member(false, ['ticket:read'])
    vi.mocked(endpoints.countTickets).mockResolvedValue({
      input: 2,
      queued: 1,
      running: 0,
    } as unknown as Awaited<ReturnType<typeof endpoints.countTickets>>)
    render(<Overview orgSlug="acme" />)
    const waiting = await screen.findByRole('link', {
      name: 'Waiting on people: tickets that need input: 2',
    })
    expect(waiting).toHaveAttribute('href', '/tickets?state=blocked')
    expect(waiting).toHaveTextContent(/^Waiting2$/)
  })

  it('counts the open PRs and links them to the filtered Projects', async () => {
    member(false, ['project:read'])
    vi.mocked(getPullRequestCounts).mockResolvedValue({
      environments: [],
      projects: [{ open: 2 }, { open: 3 }],
      teams: [],
    } as unknown as Awaited<ReturnType<typeof getPullRequestCounts>>)
    render(<Overview orgSlug="acme" />)
    const delivery = await screen.findByRole('region', { name: 'Delivery' })
    const link = await within(delivery).findByRole('link', { name: /Open PRs/ })
    expect(link).toHaveTextContent('Open PRs5')
    expect(link).toHaveAttribute('href', '/projects?has_open_prs=1')
  })

  it('shows the 30-day cost of each busy agent before its runs', async () => {
    member(false, ['ticket:read'])
    vi.mocked(endpoints.getAgentUsage).mockResolvedValue({
      agents: [{ agent_id: 'a1', cost: '1234.5', tasks: 12 }],
      days: [],
      end: '2026-12-16',
      month_to_date: {},
      start: '2026-11-17',
    } as unknown as Awaited<ReturnType<typeof endpoints.getAgentUsage>>)
    render(<Overview orgSlug="acme" />)
    const cost = await screen.findByRole('cell', { name: '$1,234.50' })
    expect(cost.nextElementSibling).toHaveTextContent(/^12$/)
  })

  it('shows a skeleton for each widget while its data loads', () => {
    member(true, [])
    render(<Overview orgSlug="acme" />)
    // The endpoints never answer, so every widget the user can read is
    // a skeleton; Resources has no data to wait for.
    for (const name of [
      'Summary',
      'Recent runs',
      'Project health',
      'Releases by environment',
      'Busiest agents',
    ])
      expect(screen.getByLabelText(name)).toHaveAttribute('aria-busy', 'true')
    for (const name of ['Running', 'Unshipped', 'Open PRs', 'Releases'])
      expect(
        within(screen.getByRole('region', { name: 'Metrics' }))
          .getByText(name)
          .closest('[aria-busy]'),
      ).not.toBeNull()
    expect(screen.getByLabelText('Resources')).not.toHaveAttribute('aria-busy')
  })

  it('shows no skeleton for a widget the user cannot read', () => {
    member(false, ['project:read'])
    render(<Overview orgSlug="acme" />)
    expect(screen.getByLabelText('Project health')).toHaveAttribute(
      'aria-busy',
      'true',
    )
    for (const name of ['Recent runs', 'Busiest agents', 'Agents'])
      expect(screen.queryByLabelText(name)).not.toBeInTheDocument()
  })
})

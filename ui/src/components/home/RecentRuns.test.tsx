import { describe, expect, it, vi } from 'vitest'

import { render, screen } from '@/test/utils'

import { RecentRuns } from './RecentRuns'

// fallow-ignore-next-line unresolved-import
vi.mock('./queries', () => ({
  useRecentTickets: () => ({
    data: [
      {
        agent_id: 'a1',
        assignee_kind: 'agent',
        cost_total: 0.5,
        created_at: '2026-12-08T00:00:00Z',
        id: 'x1',
        short_id: 'T-5',
        status: 'running',
        title: 'Bump the base image',
      },
    ],
    dataUpdatedAt: Date.parse('2026-12-08T01:00:00Z'),
  }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/agents/agentQueries', () => ({
  useAgentList: () => ({
    data: [{ id: 'a1', name: 'Upgrader' }],
    isSuccess: true,
  }),
}))

describe('RecentRuns', () => {
  it('links each row to the ticket of the run', () => {
    render(<RecentRuns orgSlug="acme" />)
    const link = screen.getByRole('link', {
      name: 'Open T-5: Bump the base image',
    })
    expect(link.getAttribute('href')).toMatch(/\/tickets\/acme\/T-5$/)
    expect(screen.getByText('Upgrader')).toBeInTheDocument()
  })
})

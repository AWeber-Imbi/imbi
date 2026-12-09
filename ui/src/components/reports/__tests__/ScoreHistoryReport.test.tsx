import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  getScoreHistoryByTeam,
  getScoreHistoryFeed,
  listTeams,
} from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { ScoreHistoryReport } from '../ScoreHistoryReport'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getScoreHistoryByTeam: vi.fn(),
  getScoreHistoryFeed: vi.fn(),
  listTeams: vi.fn(),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

const event = (
  project: string,
  team: string,
  reason: string,
  score: number,
  timestamp: string,
) => ({
  change_reason: reason,
  previous_score: score - 5,
  project_id: project,
  project_name: project,
  score,
  team_key: team,
  timestamp,
})

/** The project names in table order. */
const projects = () =>
  within(screen.getByRole('table', { name: 'Score change events' }))
    .getAllByRole('row')
    .slice(1)
    .map((r) => within(r).getAllByRole('cell')[2].textContent)

describe('ScoreHistoryReport', () => {
  beforeEach(() => {
    vi.mocked(getScoreHistoryByTeam).mockResolvedValue({
      teams: [],
    } as unknown as Awaited<ReturnType<typeof getScoreHistoryByTeam>>)
    vi.mocked(getScoreHistoryFeed).mockResolvedValue([
      event('api', 'billing', 'policy_change', 80, '2026-12-01T00:00:00Z'),
      event('web', 'search', 'gmr@example.com', 70, '2026-12-02T00:00:00Z'),
    ])
    vi.mocked(listTeams).mockResolvedValue([
      { name: 'Billing', slug: 'billing' },
      { name: 'Search', slug: 'search' },
    ] as Awaited<ReturnType<typeof listTeams>>)
  })

  it('shows skeleton rows while the feed loads', () => {
    vi.mocked(getScoreHistoryFeed).mockReturnValue(new Promise(() => {}))
    render(<ScoreHistoryReport />)
    expect(
      screen.getAllByRole('row').filter((r) => r.getAttribute('aria-busy')),
    ).toHaveLength(6)
  })

  it('sorts the feed by score on a header click', async () => {
    render(<ScoreHistoryReport />)
    await waitFor(() => expect(projects()).toEqual(['api', 'web']))
    fireEvent.click(screen.getByRole('button', { name: /^Score/ }))
    fireEvent.click(screen.getByRole('button', { name: /^Score/ }))
    expect(projects()).toEqual(['web', 'api'])
  })

  it('filters the feed by reason, a user edit counting as Attribute', async () => {
    render(<ScoreHistoryReport />)
    await waitFor(() => expect(projects()).toHaveLength(2))
    fireEvent.click(screen.getByRole('button', { name: 'Filter by reason' }))
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('Attribute'),
    )
    await waitFor(() => expect(projects()).toEqual(['web']))
  })

  it('filters the feed by team', async () => {
    render(<ScoreHistoryReport />)
    await waitFor(() => expect(projects()).toHaveLength(2))
    fireEvent.click(screen.getByRole('button', { name: 'Filter by team' }))
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('Billing'),
    )
    await waitFor(() => expect(projects()).toEqual(['api']))
  })
})

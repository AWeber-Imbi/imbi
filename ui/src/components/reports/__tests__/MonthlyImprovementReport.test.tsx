import { beforeEach, describe, expect, it, vi } from 'vitest'

import { getMonthlyImprovement, listTeams } from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { MonthlyImprovementReport } from '../MonthlyImprovementReport'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getMonthlyImprovement: vi.fn(),
  listTeams: vi.fn(),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    selectedOrganization: { name: 'Acme', slug: 'acme' },
  }),
}))

const row = (key: string, improvement: number, score: number) => ({
  current_avg_score: score,
  dimension: 'team',
  improvement,
  key,
  previous_avg_score: score - improvement,
  project_count: 1,
})

/** The team names in table order. */
const teamOrder = () =>
  screen
    .getAllByRole('row')
    .slice(1, -1)
    .map((r) => within(r).getAllByRole('cell')[0].textContent)

describe('MonthlyImprovementReport', () => {
  beforeEach(() => {
    vi.mocked(getMonthlyImprovement).mockResolvedValue([
      row('billing', 1.5, 80),
      row('search', -2, 90),
    ])
    vi.mocked(listTeams).mockResolvedValue([
      { name: 'Billing', slug: 'billing' },
      { name: 'Search', slug: 'search' },
    ] as Awaited<ReturnType<typeof listTeams>>)
  })

  it('shows skeleton rows while it loads', () => {
    vi.mocked(getMonthlyImprovement).mockReturnValue(new Promise(() => {}))
    render(<MonthlyImprovementReport />)
    expect(
      screen.getAllByRole('row').filter((r) => r.getAttribute('aria-busy')),
    ).toHaveLength(6)
  })

  it('sorts by improvement, then by team on a header click', async () => {
    render(<MonthlyImprovementReport />)
    await screen.findByText('Billing')
    expect(teamOrder()).toEqual(['1.Billing', '2.Search'])
    fireEvent.click(screen.getByRole('button', { name: /Team/ }))
    fireEvent.click(screen.getByRole('button', { name: /Team/ }))
    expect(teamOrder()).toEqual(['1.Search', '2.Billing'])
  })

  it('filters teams from the Team header', async () => {
    render(<MonthlyImprovementReport />)
    await screen.findByText('Billing')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by team' }))
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('Search'),
    )
    await waitFor(() => expect(teamOrder()).toEqual(['1.Search']))
    // The org-wide row still covers every team.
    expect(screen.getByText('Acme wide')).toBeInTheDocument()
  })
})

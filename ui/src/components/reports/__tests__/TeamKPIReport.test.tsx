import { beforeEach, describe, expect, it, vi } from 'vitest'

import { getScoreRollup, listTeams } from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { TeamKPIReport } from '../TeamKPIReport'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getScoreRollup: vi.fn(),
  listTeams: vi.fn(),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

const row = (key: string, avg: number) => ({
  avg_score: avg,
  dimension: 'team' as const,
  key,
  last_updated: null,
  latest_score: avg + 5,
})

/** The team keys in table order. */
const teamOrder = () =>
  within(screen.getByRole('table', { name: 'Team details' }))
    .getAllByRole('row')
    .slice(1)
    .map((r) => within(r).getAllByRole('cell')[0].textContent)

describe('TeamKPIReport', () => {
  beforeEach(() => {
    vi.mocked(getScoreRollup).mockResolvedValue([
      row('billing', 72),
      row('search', 90),
    ])
    vi.mocked(listTeams).mockResolvedValue([
      { name: 'Billing', slug: 'billing' },
      { name: 'Search', slug: 'search' },
    ] as Awaited<ReturnType<typeof listTeams>>)
  })

  it('shows skeleton rows while it loads', () => {
    vi.mocked(getScoreRollup).mockReturnValue(new Promise(() => {}))
    render(<TeamKPIReport />)
    expect(
      screen.getAllByRole('row').filter((r) => r.getAttribute('aria-busy')),
    ).toHaveLength(6)
    // The three stat cards show skeletons, not a dash.
    expect(screen.queryByText('—')).not.toBeInTheDocument()
  })

  it('sorts by average score, then by team on a header click', async () => {
    render(<TeamKPIReport />)
    await waitFor(() =>
      expect(teamOrder()).toEqual(['Searchsearch', 'Billingbilling']),
    )
    fireEvent.click(screen.getByRole('button', { name: /^Team/ }))
    expect(teamOrder()).toEqual(['Billingbilling', 'Searchsearch'])
  })

  it('filters teams from the Team header', async () => {
    render(<TeamKPIReport />)
    await waitFor(() => expect(teamOrder()).toHaveLength(2))
    fireEvent.click(screen.getByRole('button', { name: 'Filter by team' }))
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('Billing'),
    )
    await waitFor(() => expect(teamOrder()).toEqual(['Billingbilling']))
  })
})

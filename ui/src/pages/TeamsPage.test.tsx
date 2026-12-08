import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { TeamsPage } from './TeamsPage'

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/Navigation', () => ({ Navigation: () => null }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({ can: () => true, isAdmin: false }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({ useHasPermission: () => false }))

const stat = (projects: number, score: number) => ({
  agents: 0,
  members: 1,
  openPrs: 0,
  openTickets: 0,
  projects,
  score,
  trend: null,
  unshipped: 0,
  waiting: 0,
})

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/teams/teamData', () => ({
  useTeamStats: () => ({
    error: null,
    isLoading: false,
    stats: new Map([
      ['alpha', stat(2, 90)],
      ['beta', stat(7, 40)],
    ]),
    teams: [
      { name: 'Alpha', slug: 'alpha' },
      { name: 'Beta', slug: 'beta' },
    ],
  }),
}))

const names = () =>
  screen
    .getAllByRole('row')
    .slice(1)
    .map((r) => within(r).getAllByRole('cell')[0].textContent)

describe('TeamsPage', () => {
  it('sorts by a number column', async () => {
    render(<TeamsPage />)
    expect(names()).toEqual(['Alphaalpha', 'Betabeta'])
    fireEvent.click(screen.getByRole('button', { name: /^Projects/ }))
    await waitFor(() => expect(names()).toEqual(['Betabeta', 'Alphaalpha']))
  })

  it('hides a column from the column picker and remembers it', async () => {
    render(<TeamsPage />)
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Score' }),
    )
    await waitFor(() =>
      expect(
        screen.queryByRole('columnheader', { name: /Score/ }),
      ).not.toBeInTheDocument(),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.teams',
      '["score"]',
    )
  })
})

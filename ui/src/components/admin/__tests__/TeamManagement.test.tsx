import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { listTeams } from '@/api/endpoints'
import type { Team } from '@/types'

import { TeamManagement } from '../TeamManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createTeam: vi.fn(),
  deleteTeam: vi.fn(),
  listTeams: vi.fn(),
  updateTeam: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    selectedOrganization: { name: 'Acme', slug: 'acme' },
  }),
}))

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/settings/organization/teams']}>
        <Routes>
          <Route
            element={<TeamManagement />}
            path="/settings/:scope/:section"
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

function team(name: string, projects: number): Team {
  return {
    created_at: '2026-01-01T00:00:00Z',
    description: null,
    icon: null,
    name,
    organization: { slug: 'acme' },
    relationships: { members: { count: 0 }, projects: { count: projects } },
    slack_channel: null,
    slug: name.toLowerCase(),
    updated_at: null,
  } as unknown as Team
}

const names = () =>
  within(screen.getAllByRole('rowgroup')[1])
    .getAllByRole('row')
    .map((r) => r.textContent?.match(/Alpha|Beta/)?.[0])

describe('TeamManagement', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(listTeams).mockResolvedValue([team('Alpha', 1), team('Beta', 5)])
  })

  it('sorts from a header', async () => {
    renderPage()
    await screen.findByText('Beta')
    expect(names()).toEqual(['Alpha', 'Beta'])
    fireEvent.click(screen.getByRole('button', { name: /Projects/ }))
    expect(names()).toEqual(['Beta', 'Alpha'])
  })

  it('links each row to the team page', async () => {
    renderPage()
    await screen.findByText('Alpha')
    expect(
      screen
        .getAllByRole('link')
        .some(
          (l) =>
            l.getAttribute('href') === '/settings/organization/teams/alpha',
        ),
    ).toBe(true)
  })

  it('hides a column from the column picker', async () => {
    renderPage()
    await screen.findByText('Alpha')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Slug' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.settings-teams',
      '["slug"]',
    )
  })
})

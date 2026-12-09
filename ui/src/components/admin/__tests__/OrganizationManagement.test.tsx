import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { listOrganizations } from '@/api/endpoints'
import type { Organization } from '@/types'

import { OrganizationManagement } from '../OrganizationManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createOrganization: vi.fn(),
  deleteOrganization: vi.fn(),
  listOrganizations: vi.fn(),
  updateOrganization: vi.fn(),
}))

function org(name: string, teams: number): Organization {
  return {
    created_at: '2026-01-01T00:00:00Z',
    description: null,
    icon: null,
    name,
    relationships: {
      members: { count: 0 },
      projects: { count: 0 },
      teams: { count: teams },
    },
    slug: name.toLowerCase(),
    updated_at: null,
  } as unknown as Organization
}

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/settings/platform/organizations']}>
        <Routes>
          <Route
            element={<OrganizationManagement />}
            path="/settings/:scope/:section"
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const names = () =>
  within(screen.getAllByRole('rowgroup')[1])
    .getAllByRole('row')
    .map((r) => r.textContent?.match(/Alpha|Beta/)?.[0])

describe('OrganizationManagement', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(listOrganizations).mockResolvedValue([
      org('Alpha', 1),
      org('Beta', 5),
    ])
  })

  it('sorts from a header', async () => {
    renderPage()
    await screen.findByText('Beta')
    expect(names()).toEqual(['Alpha', 'Beta'])
    fireEvent.click(screen.getByRole('button', { name: /Teams/ }))
    expect(names()).toEqual(['Beta', 'Alpha'])
  })

  it('links each row to the organization page', async () => {
    renderPage()
    await screen.findByText('Alpha')
    expect(
      screen
        .getAllByRole('link')
        .some(
          (l) =>
            l.getAttribute('href') === '/settings/platform/organizations/alpha',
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
      'columns.settings-organizations',
      '["slug"]',
    )
  })
})

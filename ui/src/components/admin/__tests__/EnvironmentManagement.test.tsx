import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { listEnvironments } from '@/api/endpoints'
import type { Environment } from '@/types'

import { EnvironmentManagement } from '../EnvironmentManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createEnvironment: vi.fn(),
  deleteEnvironment: vi.fn(),
  listEnvironments: vi.fn(),
  updateEnvironment: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    selectedOrganization: { name: 'Acme', slug: 'acme' },
  }),
}))

function env(name: string, projects: number): Environment {
  return {
    created_at: '2026-01-01T00:00:00Z',
    description: null,
    icon: null,
    label_color: null,
    name,
    organization: { slug: 'acme' },
    relationships: { projects: { count: projects } },
    slug: name.toLowerCase(),
    sort_order: projects,
    terminal: false,
    updated_at: null,
  } as unknown as Environment
}

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/settings/organization/environments']}>
        <Routes>
          <Route
            element={<EnvironmentManagement />}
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

describe('EnvironmentManagement', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(listEnvironments).mockResolvedValue([
      env('Alpha', 1),
      env('Beta', 5),
    ])
  })

  it('sorts from a header', async () => {
    renderPage()
    await screen.findByText('Beta')
    expect(names()).toEqual(['Alpha', 'Beta'])
    fireEvent.click(screen.getByRole('button', { name: /Projects/ }))
    expect(names()).toEqual(['Beta', 'Alpha'])
  })

  it('links each row to the environment page', async () => {
    renderPage()
    await screen.findByText('Alpha')
    expect(
      screen
        .getAllByRole('link')
        .some(
          (l) =>
            l.getAttribute('href') ===
            '/settings/organization/environments/alpha',
        ),
    ).toBe(true)
  })

  it('marks a terminal environment with a tooltip', async () => {
    vi.mocked(listEnvironments).mockResolvedValue([
      { ...env('Alpha', 1), terminal: true },
    ])
    renderPage()
    fireEvent.focus(await screen.findByLabelText('Terminal environment'))
    expect(
      await screen.findByRole('tooltip', { name: /ends the promotion/ }),
    ).toBeInTheDocument()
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
      'columns.environments',
      '["slug"]',
    )
  })
})

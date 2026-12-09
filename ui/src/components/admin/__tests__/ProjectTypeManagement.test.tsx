import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { listProjectTypes } from '@/api/endpoints'
import type { ProjectType } from '@/types'

import { ProjectTypeManagement } from '../ProjectTypeManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createProjectType: vi.fn(),
  deleteProjectType: vi.fn(),
  listProjectTypes: vi.fn(),
  updateProjectType: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    selectedOrganization: { name: 'Acme', slug: 'acme' },
  }),
}))

function projectType(name: string, projects: number): ProjectType {
  return {
    created_at: '2026-01-01T00:00:00Z',
    description: null,
    icon: null,
    name,
    organization: { slug: 'acme' },
    relationships: { projects: { count: projects } },
    slug: name.toLowerCase(),
    updated_at: null,
  } as unknown as ProjectType
}

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/settings/organization/project-types']}>
        <Routes>
          <Route
            element={<ProjectTypeManagement />}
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

describe('ProjectTypeManagement', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(listProjectTypes).mockResolvedValue([
      projectType('Alpha', 1),
      projectType('Beta', 5),
    ])
  })

  it('sorts from a header', async () => {
    renderPage()
    await screen.findByText('Beta')
    expect(names()).toEqual(['Alpha', 'Beta'])
    fireEvent.click(screen.getByRole('button', { name: /Projects/ }))
    expect(names()).toEqual(['Beta', 'Alpha'])
  })

  it('links each row to the project type form', async () => {
    renderPage()
    await screen.findByText('Alpha')
    expect(
      screen
        .getAllByRole('link')
        .some(
          (l) =>
            l.getAttribute('href') ===
            '/settings/organization/project-types/alpha/edit',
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
      'columns.project-types',
      '["slug"]',
    )
  })
})
